// Package dispatcher provides actors, worker pool coordination, and IO monad execution.
// Mor: (Task, StorageMode, CacheDir) -> (TrackHash, DemucsSR, DemucsStems, ArenaSet, Error)
package dispatcher

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"time"
)

var demucsWavefrontGeneration atomic.Uint64

type stemWavefrontJob struct {
	event DemucsStemReadyEvent
}

// stemWavefront has exactly one consumer per feature lane. Each job contains a
// single frozen stem, so transfer of later stems remains backpressured while
// the first published stem is being analyzed. It intentionally sits after
// Demucs inference and does not affect model execution or its output order.
type stemWavefront struct {
	ctx       context.Context
	lifecycle *StemLifecycle
	run       func(context.Context, FeatureLane, ExtractAllPayload) (*DaemonResponse, error)
	cpuJobs   chan stemWavefrontJob
	gpuJobs   chan stemWavefrontJob
	closeOnce sync.Once
	wg        sync.WaitGroup

	mu        sync.Mutex
	err       error
	trackHash string
	sr        int
	published map[string]struct{}
	cpu       *DaemonResponse
	gpu       *DaemonResponse
}

func newStemWavefront(ctx context.Context, numStems int, lifecycle *StemLifecycle, cpuConsumers int, run func(context.Context, FeatureLane, ExtractAllPayload) (*DaemonResponse, error)) (*stemWavefront, error) {
	if ctx == nil || lifecycle == nil || run == nil {
		return nil, fmt.Errorf("stem wavefront requires context, lifecycle, and lane runner")
	}
	if cpuConsumers < 1 {
		cpuConsumers = 1
	}
	w := &stemWavefront{
		ctx:       ctx,
		lifecycle: lifecycle,
		run:       run,
		cpuJobs:   make(chan stemWavefrontJob, numStems),
		gpuJobs:   make(chan stemWavefrontJob, numStems),
		published: make(map[string]struct{}),
		cpu:       &DaemonResponse{Librosa: make(map[string]interface{}), Essentia: make(map[string]interface{})},
		gpu:       &DaemonResponse{Tensor: make(map[string]interface{})},
	}
	w.wg.Add(1 + cpuConsumers)
	for i := 0; i < cpuConsumers; i++ {
		go w.consume(FeatureLaneCPU, w.cpuJobs)
	}
	go w.consume(FeatureLaneGPU, w.gpuJobs)
	return w, nil
}

func (w *stemWavefront) Publish(event DemucsStemReadyEvent) error {
	if err := w.lifecycle.Publish(event.RequestID, event.Generation, event.Stem); err != nil {
		return err
	}
	select {
	case published := <-w.lifecycle.ReadyEvents():
		if published != (StemReadyEvent{RequestID: event.RequestID, Generation: event.Generation, Stem: event.Stem}) {
			err := fmt.Errorf("stem lifecycle published an unexpected event: %+v", published)
			w.fail(err)
			return err
		}
	case <-w.ctx.Done():
		return context.Cause(w.ctx)
	}

	w.mu.Lock()
	if w.trackHash == "" {
		w.trackHash, w.sr = event.AudioHash, event.SR
	} else if w.trackHash != event.AudioHash || w.sr != event.SR {
		w.mu.Unlock()
		err := fmt.Errorf("stem transfer metadata differs within one Demucs request")
		w.fail(err)
		return err
	}
	w.published[event.Stem] = struct{}{}
	w.mu.Unlock()

	job := stemWavefrontJob{event: event}
	for _, jobs := range []chan stemWavefrontJob{w.cpuJobs, w.gpuJobs} {
		select {
		case jobs <- job:
		case <-w.ctx.Done():
			return context.Cause(w.ctx)
		}
	}
	return nil
}

// ValidateFinalStems prevents a truncated event stream from silently
// producing partial legacy JSON after the final Demucs response arrives.
func (w *stemWavefront) ValidateFinalStems(stems map[string]StemInfo) error {
	w.mu.Lock()
	defer w.mu.Unlock()
	if len(stems) == 0 || len(stems) != len(w.published) {
		return fmt.Errorf("Demucs final stems and published stems differ")
	}
	for stem := range stems {
		if _, ok := w.published[stem]; !ok {
			return fmt.Errorf("Demucs final stem %q was never published", stem)
		}
	}
	return nil
}

func (w *stemWavefront) CloseInput() {
	w.closeOnce.Do(func() {
		close(w.cpuJobs)
		close(w.gpuJobs)
	})
}

func (w *stemWavefront) Fail(err error) {
	if err == nil {
		err = ErrStemTransition
	}
	w.fail(err)
}

func (w *stemWavefront) fail(err error) {
	w.mu.Lock()
	if w.err == nil {
		w.err = err
	}
	w.mu.Unlock()
	w.lifecycle.Fail(err)
}

func (w *stemWavefront) Wait() (*DaemonResponse, *DaemonResponse, string, int, error) {
	w.wg.Wait()
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.err != nil {
		return nil, nil, "", 0, w.err
	}
	if err := context.Cause(w.ctx); err != nil {
		return nil, nil, "", 0, err
	}
	if w.trackHash == "" || w.sr <= 0 {
		return nil, nil, "", 0, fmt.Errorf("Demucs completed without a published stem")
	}
	return w.cpu, w.gpu, w.trackHash, w.sr, nil
}

func (w *stemWavefront) consume(lane FeatureLane, jobs <-chan stemWavefrontJob) {
	defer w.wg.Done()
	for {
		select {
		case <-w.ctx.Done():
			return
		case job, ok := <-jobs:
			if !ok {
				return
			}
			if err := w.lifecycle.Acquire(job.event.Generation, job.event.Stem); err != nil {
				w.fail(fmt.Errorf("acquire %s stem %q: %w", lane, job.event.Stem, err))
				return
			}
			payload := ExtractAllPayload{
				SR:        job.event.SR,
				TrackHash: job.event.AudioHash,
				Stems:     map[string]StemInfo{job.event.Stem: job.event.Info},
			}
			response, runErr := w.run(w.ctx, lane, payload)
			releaseErr := w.lifecycle.Release(job.event.Generation, job.event.Stem)
			if runErr != nil || releaseErr != nil {
				w.fail(errors.Join(wrapFeatureLaneError(lane, runErr), releaseErr))
				return
			}
			if response == nil {
				w.fail(fmt.Errorf("%s feature lane returned no response", lane))
				return
			}
			w.merge(lane, response)
		}
	}
}

func (w *stemWavefront) merge(lane FeatureLane, response *DaemonResponse) {
	w.mu.Lock()
	defer w.mu.Unlock()
	switch lane {
	case FeatureLaneCPU:
		mergeFeatureMap(w.cpu.Librosa, response.Librosa)
		mergeFeatureMap(w.cpu.Essentia, response.Essentia)
	case FeatureLaneGPU:
		mergeFeatureMap(w.gpu.Tensor, response.Tensor)
	}
}

func mergeFeatureMap(dst, src map[string]interface{}) {
	for key, value := range src {
		if nested, ok := value.(map[string]interface{}); ok {
			if existing, ok := dst[key].(map[string]interface{}); ok {
				mergeFeatureMap(existing, nested)
				continue
			}
			copy := make(map[string]interface{}, len(nested))
			mergeFeatureMap(copy, nested)
			dst[key] = copy
			continue
		}
		dst[key] = value
	}
}

func freezeStemForWavefront(storageMode StorageMode, arenaSet *WorkerArenaSet, stem string) error {
	if storageMode != StorageModeSHM || arenaSet == nil {
		return nil
	}
	arena, ok := arenaSet.arenas[stem]
	if !ok {
		return fmt.Errorf("missing SHM arena for published stem %q", stem)
	}
	if err := arena.Freeze(); err != nil {
		return fmt.Errorf("freeze published stem %q: %w", stem, err)
	}
	return nil
}

func waitForExecutionDelay(ctx context.Context, delay time.Duration) error {
	if delay <= 0 {
		return nil
	}
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-timer.C:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// executeDemucsStage allocates SHM arenas (if SHM mode) and executes Demucs source separation via DemucsDaemonPool.
// SideEffectFn: executeDemucsStage (IO Monad)
func (d *Dispatcher) executeDemucsStage(
	id int,
	task TaskPayload,
	storageMode StorageMode,
	cacheDir string,
	currentCfg Config,
	stems []string,
) (audioHash string, sampleRate int, stemInfos map[string]StemInfo, resultArenaSet *WorkerArenaSet, features *FeatureOutputs, retErr error) {
	demucsTimeoutDur := ComputeAdaptiveTimeoutPure(
		task,
		currentCfg.DemucsTimeoutSec,
		currentCfg.AdaptiveTimeoutRatio,
		currentCfg.MaxAdaptiveTimeoutSec,
	)
	ctxParent := d.currentExecutionContext()
	ctxDemucs, cancelDemucs := context.WithTimeout(ctxParent, demucsTimeoutDur)
	defer cancelDemucs()

	featureTimeoutDur := ComputeAdaptiveTimeoutPure(
		task,
		currentCfg.FeatureExtractTimeoutSec,
		currentCfg.AdaptiveTimeoutRatio,
		currentCfg.MaxAdaptiveTimeoutSec,
	)
	ctxPost, cancelPost := context.WithTimeout(ctxParent, demucsTimeoutDur+featureTimeoutDur)
	defer cancelPost()

	if delaySec := currentCfg.ShmAllocationDelaySec; delaySec > 0 {
		if err := waitForExecutionDelay(ctxDemucs, time.Duration(delaySec)*time.Second); err != nil {
			return "", 0, nil, nil, nil, fmt.Errorf("SHM allocation delay cancelled: %w", err)
		}
	}

	var arenaSet *WorkerArenaSet
	var tagsMap map[string]string
	var arenaCleanupErr error
	defer func() {
		retErr = errors.Join(retErr, arenaCleanupErr)
	}()
	closeArenaOnError := func() {
		if arenaSet != nil {
			arenaCleanupErr = errors.Join(arenaCleanupErr, arenaSet.UnfreezeAll(), arenaSet.Close())
			arenaSet = nil
		}
	}

	if storageMode == StorageModeSHM {
		var allocErr error
		arenaSet, tagsMap, allocErr = d.allocateDemucsStorageArenas(ctxDemucs, id, task, stems, currentCfg)
		if allocErr != nil {
			closeArenaOnError()
			return "", 0, nil, nil, nil, allocErr
		}
	}

	// Actual GPU/Demucs execution capacity is acquired only after the backing
	// storage has been successfully prepared. A task waiting on SHM therefore
	// cannot consume an execution slot.
	d.LogInfo("[W-%d] [IO Monad] Waiting for Adaptive Demucs execution slot (limit: %d)...", id, d.demucsScheduler.GetLimit())
	if err := d.demucsScheduler.AcquireWithContext(ctxDemucs); err != nil {
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("%w: failed to acquire Demucs slot (timeout/cancelled): %w", ErrRetryableTimeout, err)
	}
	demucsReleased := false
	defer func() {
		if !demucsReleased {
			d.demucsScheduler.Release()
		}
	}()

	executionLease, err := d.reserveExecutionAdmission()
	if err != nil {
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("%w: failed to reserve CPU/GPU/Demucs execution lease: %w", ErrRetryableTimeout, err)
	}
	leaseReleased := false
	defer func() {
		if !leaseReleased {
			d.releaseExecutionAdmission(executionLease)
		}
	}()

	endSampleParam := task.EndSample
	if endSampleParam == 0 {
		endSampleParam = -1
	}
	demucsStageStart := time.Now()

	demucsClient, dErr := d.demucsPool.Acquire(ctxDemucs)
	if dErr != nil {
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("failed to acquire Demucs daemon for separation: %w", dErr)
	}

	generation := demucsWavefrontGeneration.Add(1)
	requestID := fmt.Sprintf("demucs-%d-%d", generation, time.Now().UnixNano())
	lifecycle, waveCtx, err := NewStemLifecycle(ctxPost, requestID, generation, stems, 2, 1)
	if err != nil {
		d.demucsPool.Release(demucsClient)
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("create stem lifecycle: %w", err)
	}
	defer lifecycle.Close()
	cpuConsumers := GetCPUConsumerCount(task, d.GetConfig().NumWorkers, len(stems))
	wavefront, err := newStemWavefront(waveCtx, len(stems), lifecycle, cpuConsumers, func(ctx context.Context, lane FeatureLane, payload ExtractAllPayload) (*DaemonResponse, error) {
		return d.executeFeatureLane(ctx, lane, payload)
	})
	if err != nil {
		d.demucsPool.Release(demucsClient)
		closeArenaOnError()
		return "", 0, nil, nil, nil, err
	}

	gpuArbiterReleased := false
	if err := d.gpuArbiter.Acquire(ctxDemucs); err != nil {
		d.demucsPool.Release(demucsClient)
		closeArenaOnError()
		// Preserve context cancellation versus our own internal timeouts.
		if errors.Is(err, context.DeadlineExceeded) {
			return "", 0, nil, nil, nil, fmt.Errorf("%w: failed to acquire GPU arbiter: %w", ErrRetryableTimeout, err)
		}
		return "", 0, nil, nil, nil, err
	}
	defer func() {
		if !gpuArbiterReleased {
			d.gpuArbiter.Release()
		}
	}()

	d.LogInfo("[DemucsQueue] Processing next queued item: %q", taskQueueLabel(task))
	downstreamLogged := false
	sepResp, sepErr := demucsClient.SeparateWithEvents(ctxDemucs, DemucsSeparatePayload{
		RequestID:      requestID,
		FlacPath:       task.FlacPath,
		ShmTags:        tagsMap,
		StorageMode:    string(storageMode),
		TempDir:        cacheDir,
		StartSample:    task.StartSample,
		EndSample:      endSampleParam,
		UseDml:         false,
		Generation:     generation,
		RequestedStems: stems,
	}, func(event DemucsStemReadyEvent) error {
		if err := freezeStemForWavefront(storageMode, arenaSet, event.Stem); err != nil {
			return err
		}
		if err := wavefront.Publish(event); err != nil {
			return err
		}
		if !downstreamLogged {
			d.LogInfo("[DemucsQueue] Stem ready; parallel feature processing started, DB ingest follows: %q", taskQueueLabel(task))
			downstreamLogged = true
		}
		return nil
	})

	if d.statsTracker != nil {
		d.statsTracker.RecordStageDuration("demucs", time.Since(demucsStageStart))
	}

	if !gpuArbiterReleased {
		d.gpuArbiter.Release()
		gpuArbiterReleased = true
	}
	d.demucsPool.Release(demucsClient)
	// Release executionLease BEFORE demucsScheduler (strict LIFO) so the next
	// worker waking from demucsScheduler.AcquireWithContext cannot race on
	// reserveExecutionAdmission().
	if !leaseReleased {
		d.releaseExecutionAdmission(executionLease)
		leaseReleased = true
	}
	if !demucsReleased {
		d.demucsScheduler.Release()
		demucsReleased = true
	}

	// Overlap CPU-only harmonics extraction with the tail of wavefront.Wait()
	// while all stem SHM arenas are already written and frozen.
	type harmonicsResult struct {
		out string
		err error
	}
	var harmDone chan harmonicsResult
	if sepErr == nil && sepResp != nil && len(sepResp.Stems) > 0 && d.cpuDaemonPool != nil {
		harmSR := sepResp.SR
		if harmSR == 0 {
			harmSR = 44100
		}
		harmHash := sepResp.AudioHash
		harmStems := sepResp.Stems
		harmDone = make(chan harmonicsResult, 1)
		go func() {
			out, hErr := d.executeHarmonicsStage(waveCtx, harmSR, harmHash, harmStems)
			harmDone <- harmonicsResult{out: out, err: hErr}
		}()
	}

	var cpuResp *DaemonResponse
	var gpuResp *DaemonResponse
	var waveHash string
	var waveSR int
	var waveErr error

	if sepErr != nil {
		wavefront.Fail(sepErr)
	}
	wavefront.CloseInput()
	cpuResp, gpuResp, waveHash, waveSR, waveErr = wavefront.Wait()

	var harmRes harmonicsResult
	if harmDone != nil {
		harmRes = <-harmDone
	}

	cleanupErr := d.cleanupDemucsGPULane(ctxPost, sepErr != nil || waveErr != nil)

	if sepErr != nil {
		if cleanupErr != nil {
			sepErr = fmt.Errorf("%w; additionally, GPU cleanup failed: %v", sepErr, cleanupErr)
		}
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("Demucs daemon separation failed: %w", sepErr)
	}

	if waveErr != nil {
		if cleanupErr != nil {
			waveErr = fmt.Errorf("%w; additionally, GPU cleanup failed: %v", waveErr, cleanupErr)
		}
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("post-inference stem wavefront failed: %w", waveErr)
	}

	if cleanupErr != nil {
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("GPU cleanup failed: %w", cleanupErr)
	}

	if harmDone != nil && harmRes.err != nil {
		closeArenaOnError()
		return "", 0, nil, nil, nil, harmRes.err
	}

	if sepResp.AudioHash != waveHash || sepResp.SR != waveSR {
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("final Demucs response does not match stem transfer metadata")
	}
	if err := wavefront.ValidateFinalStems(sepResp.Stems); err != nil {
		closeArenaOnError()
		return "", 0, nil, nil, nil, err
	}
	harmOut := ""
	if harmDone != nil {
		harmOut = harmRes.out
	}
	bundle, err := JoinFeatureBundle(cpuResp, gpuResp, sepResp.Stereo, harmOut)
	if err != nil {
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("join stem wavefront features: %w", err)
	}
	joinedFeatures, err := bundle.ToFeatureOutputs()
	if err != nil {
		closeArenaOnError()
		return "", 0, nil, nil, nil, fmt.Errorf("serialize stem wavefront features: %w", err)
	}
	d.recordFeatureLaneStats(demucsStageStart, cpuResp, gpuResp)

	if d.statsTracker != nil && sepResp.Profile != nil {
		for step, dur := range sepResp.Profile {
			d.statsTracker.RecordPythonStepDuration("demucs", step, dur)
		}
	}

	demucsSR := sepResp.SR
	if demucsSR == 0 {
		demucsSR = 44100
	}

	if storageMode == StorageModeSHM && arenaSet != nil {
		if err := arenaSet.VerifyIntegrity(stems); err != nil {
			closeArenaOnError()
			return "", 0, nil, nil, nil, fmt.Errorf("SHM integrity verification failed: %w", err)
		}
	}

	return sepResp.AudioHash, demucsSR, sepResp.Stems, arenaSet, joinedFeatures, nil
}

// executeMixOnlyStage decodes the original mix into one bounded backing area
// and runs the feature lanes without invoking Demucs inference.
func (d *Dispatcher) executeMixOnlyStage(id int, task TaskPayload, storageMode StorageMode, cacheDir string, cfg Config) (string, *FeatureOutputs, *WorkerArenaSet, error) {
	timeout := ComputeAdaptiveTimeoutPure(task, cfg.FeatureExtractTimeoutSec, cfg.AdaptiveTimeoutRatio, cfg.MaxAdaptiveTimeoutSec)
	ctx, cancel := context.WithTimeout(d.currentExecutionContext(), timeout)
	defer cancel()

	var arenaSet *WorkerArenaSet
	tags := map[string]string{}
	if storageMode == StorageModeSHM {
		ratio := cfg.ShmExpansionRatio
		if ratio <= 0 {
			ratio = 3.5
		}
		arenaSet = d.arenaPool.GetWorkerArenaSet(id)
		if _, err := arenaSet.GetOrCreateArena("mix", uint32(EstimateShmSizeForTaskWithRatio(task, ratio))); err != nil {
			arenaSet.Close()
			return "", nil, nil, fmt.Errorf("allocate mix SHM: %w", err)
		}
		tags = arenaSet.GetTagsMap()
	}
	closeOnError := func() {
		if arenaSet != nil {
			arenaSet.Close()
			arenaSet = nil
		}
	}
	client, err := d.demucsPool.Acquire(ctx)
	if err != nil {
		closeOnError()
		return "", nil, nil, fmt.Errorf("acquire decoder daemon: %w", err)
	}
	d.LogInfo("[DemucsQueue] Processing next queued item: %q", taskQueueLabel(task))
	endSample := task.EndSample
	if endSample == 0 {
		endSample = -1
	}
	response, err := client.DecodeMix(ctx, DemucsSeparatePayload{
		FlacPath: task.FlacPath, ShmTags: tags, StorageMode: string(storageMode), TempDir: cacheDir,
		StartSample: task.StartSample, EndSample: endSample,
	})
	d.demucsPool.Release(client)
	if err != nil {
		closeOnError()
		return "", nil, nil, fmt.Errorf("decode raw mix: %w", err)
	}
	if storageMode == StorageModeSHM {
		if err := freezeStemForWavefront(storageMode, arenaSet, "mix"); err != nil {
			closeOnError()
			return "", nil, nil, err
		}
	}
	features, err := d.executeFeaturesStage(response.SR, response.AudioHash, response.Stems, arenaSet, storageMode, task, cfg)
	if err != nil {
		closeOnError()
		return "", nil, nil, err
	}
	if len(response.Stereo) > 0 {
		mergedLib, mergeErr := mergeStereoIntoLibrosaJSON(features.LibOut, response.Stereo)
		if mergeErr != nil {
			closeOnError()
			return "", nil, nil, fmt.Errorf("merge mix stereo features: %w", mergeErr)
		}
		features.LibOut = mergedLib
	}
	return response.AudioHash, features, arenaSet, nil
}

// allocateDemucsStorageArenas waits for physical memory headroom and allocates
// or reuses SHM arenas for every stem required by Demucs separation.
func (d *Dispatcher) allocateDemucsStorageArenas(
	ctx context.Context,
	workerID int,
	task TaskPayload,
	stems []string,
	currentCfg Config,
) (*WorkerArenaSet, map[string]string, error) {
	ratio := currentCfg.ShmExpansionRatio
	if ratio <= 0 {
		ratio = 3.5
	}
	estimatedSize := uint32(EstimateShmSizeForTaskWithRatio(task, ratio))

	shmAllocStart := time.Now()
	d.allocMutex.Lock()
	arenaSet := d.arenaPool.GetWorkerArenaSet(workerID)
	for {
		memInfo, err := d.observer().GetMemoryInfo()
		if err != nil || memInfo == nil {
			d.LogWarn("[W-%d] Memory check failed: %v", workerID, err)
			break
		}
		availPhysMem := memInfo.AvailPhys
		totalStemsNeeded := uint64(estimatedSize) * uint64(len(stems))
		requiredMem := totalStemsNeeded + (2 * 1024 * 1024 * 1024)
		if availPhysMem > requiredMem {
			break
		}
		d.LogInfo("[W-%d] Waiting for memory for all stems (%d MB total)... (Avail: %d MB)", workerID, totalStemsNeeded/1024/1024, availPhysMem/1024/1024)

		d.allocMutex.Unlock()
		if err := waitForExecutionDelay(ctx, 3*time.Second); err != nil {
			return arenaSet, nil, fmt.Errorf("memory wait cancelled: %w", err)
		}
		d.allocMutex.Lock()
	}

	retryCount := currentCfg.ShmRetryCount
	if retryCount <= 0 {
		retryCount = 5
	}
	retryDelaySec := currentCfg.ShmRetryDelaySec
	if retryDelaySec <= 0 {
		retryDelaySec = 8
	}

	var allocError error
	for attempt := 1; attempt <= retryCount; attempt++ {
		allocError = nil
		for _, stem := range stems {
			if _, err := arenaSet.GetOrCreateArena(stem, estimatedSize); err != nil {
				allocError = fmt.Errorf("Failed to allocate/reuse SHM arena for %s (attempt %d/%d): %v", stem, attempt, retryCount, err)
				break
			}
		}
		if allocError == nil {
			break
		}

		if attempt < retryCount {
			d.LogWarn("[W-%d] SHM arena allocation limit hit (attempt %d/%d): %v. Throttling queue & sleeping %d seconds...", workerID, attempt, retryCount, allocError, retryDelaySec)
			d.allocMutex.Unlock()
			if err := waitForExecutionDelay(ctx, time.Duration(retryDelaySec)*time.Second); err != nil {
				return arenaSet, nil, fmt.Errorf("SHM retry delay cancelled: %w", err)
			}
			d.allocMutex.Lock()
		}
	}
	d.allocMutex.Unlock()

	if d.statsTracker != nil {
		d.statsTracker.RecordShmAllocDuration(time.Since(shmAllocStart))
		d.statsTracker.RecordStageDuration("shm_alloc", time.Since(shmAllocStart))
	}
	if allocError != nil {
		return arenaSet, nil, allocError
	}
	return arenaSet, arenaSet.GetTagsMap(), nil
}

// cleanupDemucsGPULane empties CUDA cache via the GPU feature daemon and retains
// one warm daemon on healthy runs (trimming to 0 on any upstream or cleanup error).
func (d *Dispatcher) cleanupDemucsGPULane(ctx context.Context, upstreamFailed bool) error {
	var cleanupErr error
	if err := d.gpuArbiter.Acquire(ctx); err == nil {
		gpuClient, err := d.gpuDaemonPool.Acquire(ctx)
		if err == nil {
			cleanupErr = gpuClient.CleanupGPU(ctx)
			d.gpuDaemonPool.Release(gpuClient)
		} else {
			cleanupErr = fmt.Errorf("acquire GPU daemon for cleanup: %w", err)
		}
		if d.gpuDaemonPool != nil {
			if cleanupErr != nil || upstreamFailed {
				d.gpuDaemonPool.TrimIdle(0)
			} else {
				d.gpuDaemonPool.TrimIdle(1)
			}
		}
		d.gpuArbiter.Release()
		return cleanupErr
	} else {
		cleanupErr = fmt.Errorf("acquire GPU arbiter for cleanup: %w", err)
		if d.gpuDaemonPool != nil {
			d.gpuDaemonPool.TrimIdle(0)
		}
		return cleanupErr
	}
}
