// Package dispatcher provides actors, worker pool coordination, and IO monad execution.
// Core Orchestrator Functor & Worker Coordination
package dispatcher

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"flac_analyzer/orchestrator/logger"
	"flac_analyzer/orchestrator/metrics"
	"flac_analyzer/orchestrator/state"
	"flac_analyzer/orchestrator/sysinfo"

	_ "github.com/lib/pq"
)

var ErrRetryableTimeout = errors.New("retryable timeout")

// Dispatcher coordinates actor message passing, process pooling, and SHM zero-copy pipeline execution.
type Dispatcher struct {
	configMu               sync.RWMutex
	config                 Config
	executionCtxMu         sync.RWMutex
	executionCtx           context.Context
	db                     *state.DB
	pgDB                   *sql.DB
	taskQueue              chan TaskPayload
	workerReadyCh          chan struct{}
	queueIntakeSequence    atomic.Uint64
	taskWakeCh             chan struct{}
	taskFeederCtx          context.Context
	cancelTaskFeeder       context.CancelFunc
	taskFeederWg           sync.WaitGroup
	lifecycleCtx           context.Context
	cancelLifecycle        context.CancelFunc
	activeTaskCount        int32
	ingestQueue            chan IngestPayload
	ingestWg               sync.WaitGroup
	ingestCtx              context.Context
	cancelIngest           context.CancelFunc
	allocMutex             sync.Mutex
	wg                     sync.WaitGroup
	logLevel               LogLevel
	eventLog               EventLogger
	skipDupByHash          bool
	admissionMu            sync.Mutex
	admission              *AdmissionController
	taskLeases             map[string]AdmissionLease
	reserveTaskFn          func(TaskPayload) (AdmissionLease, error)
	prepareAnalysisFn      func(context.Context, []TaskPayload) ([]TaskPayload, error)
	executeTaskFn          func(int, TaskPayload)
	pressureMu             sync.Mutex
	memoryPressure         MemoryPressureState
	parkLogMu              sync.Mutex
	parkLogReasons         map[string]time.Time
	arenaPool              *ShmArenaPool
	statsTracker           *StatsTracker
	cpuDaemonPool          *WorkerDaemonPool
	gpuDaemonPool          *WorkerDaemonPool
	demucsPool             *DemucsDaemonPool
	demucsScheduler        *AdaptiveDemucsScheduler
	gpuArbiter             *GPUArbiter
	sysObserver            sysinfo.SystemObserver
	clock                  sysinfo.Clock
	telemetrySink          metrics.TelemetrySink
	catalogRepo            CatalogRepository
	ingestStore            IngestStore
}

func (d *Dispatcher) catalog() CatalogRepository {
	if d != nil && d.catalogRepo != nil {
		return d.catalogRepo
	}
	if d == nil {
		return NewPostgresCatalogStore(nil, "")
	}
	return NewPostgresCatalogStore(d.pgDB, filepath.Join(findProjectRoot(), "send_failed.db"))
}

func (d *Dispatcher) ingestRepo() IngestStore {
	if d != nil && d.ingestStore != nil {
		return d.ingestStore
	}
	if d == nil {
		return NewPostgresCatalogStore(nil, "")
	}
	return NewPostgresCatalogStore(d.pgDB, filepath.Join(findProjectRoot(), "send_failed.db"))
}

func (d *Dispatcher) observer() sysinfo.SystemObserver {
	if d != nil && d.sysObserver != nil {
		return d.sysObserver
	}
	return sysinfo.NewDefaultSystemObserver(sysinfo.DefaultGpuMonitor())
}

func (d *Dispatcher) now() time.Time {
	if d != nil && d.clock != nil {
		return d.clock.Now()
	}
	return time.Now()
}

func (d *Dispatcher) telemetry() metrics.TelemetrySink {
	if d != nil && d.telemetrySink != nil {
		return d.telemetrySink
	}
	return metrics.NewPrometheusTelemetrySink()
}

func (d *Dispatcher) currentExecutionContext() context.Context {
	d.executionCtxMu.RLock()
	defer d.executionCtxMu.RUnlock()
	if d.executionCtx != nil {
		return d.executionCtx
	}
	return context.Background()
}

// NewDispatcher initializes all child worker pools, semaphores, and database connections.
// SideEffectFn: NewDispatcher
func NewDispatcher(cfg Config, db *state.DB) *Dispatcher {
	observer := sysinfo.NewDefaultSystemObserver(sysinfo.DefaultGpuMonitor())
	clock := sysinfo.SystemClock{}
	telemetry := metrics.NewPrometheusTelemetrySink()
	observer.SetDedicatedVramTotalGB(cfg.DedicatedVramTotalGB)
	var pgConn *sql.DB
	if cfg.DatabaseURL != "" {
		if conn, err := sql.Open("postgres", cfg.DatabaseURL); err == nil {
			conn.SetMaxOpenConns(20)
			conn.SetMaxIdleConns(5)
			conn.SetConnMaxLifetime(5 * time.Minute)
			pgConn = conn
		} else {
			log.Printf("[WARN] [Dispatcher] Failed to initialize PostgreSQL connection; database-backed features are unavailable")
		}
	}

	parentDir := findProjectRoot()
	pythonPath := "python.exe"
	venvPython := filepath.Join(parentDir, ".venv", "Scripts", "python.exe")
	if _, err := os.Stat(venvPython); err == nil {
		pythonPath = venvPython
	} else {
		venvPythonUnix := filepath.Join(parentDir, ".venv", "bin", "python")
		if _, err := os.Stat(venvPythonUnix); err == nil {
			pythonPath = venvPythonUnix
		}
	}
	var envVars []string
	for k, v := range cfg.PythonEnv {
		envVars = append(envVars, fmt.Sprintf("%s=%s", strings.ToUpper(k), v))
	}
	cpuDaemonPool := NewWorkerDaemonPool(cfg.NumWorkers, pythonPath, parentDir, envVars, func(format string, v ...interface{}) {
		log.Printf(format, v...)
	}, WorkerDaemonRoleCPU)
	gpuDaemonPool := NewWorkerDaemonPool(1, pythonPath, parentDir, envVars, func(format string, v ...interface{}) {
		log.Printf(format, v...)
	}, WorkerDaemonRoleFeatureGPU)

	statsTracker := NewStatsTracker()
	statsTracker.SetSystemObserver(observer)
	statsTracker.SetClock(clock)

	// Demucs owns a single dedicated GPU slot; feature extraction uses its own pool.
	demucsPool := NewDemucsDaemonPool(1, pythonPath, parentDir, envVars, func(format string, v ...interface{}) {
		log.Printf(format, v...)
	})
	demucsScheduler := NewAdaptiveDemucsScheduler(1, 1, 0.50, 4*1024*1024*1024, statsTracker)
	demucsScheduler.SetSystemObserver(observer)

	dbTimeout := cfg.DBTimeoutSec
	if dbTimeout <= 0 {
		dbTimeout = 20
	}
	cfg.DBTimeoutSec = dbTimeout

	ingestCtx, cancelIngest := context.WithCancel(context.Background())
	taskFeederCtx, cancelTaskFeeder := context.WithCancel(context.Background())
	lifecycleCtx, cancelLifecycle := context.WithCancel(context.Background())
	readyCapacity := cfg.NumWorkers
	if readyCapacity < 1 {
		readyCapacity = 1
	}

	catalogStore := NewPostgresCatalogStore(pgConn, filepath.Join(parentDir, "send_failed.db"))

	return &Dispatcher{
		config:                 cfg,
		db:                     db,
		pgDB:                   pgConn,
		catalogRepo:            catalogStore,
		ingestStore:            catalogStore,
		taskQueue:              make(chan TaskPayload),
		workerReadyCh:          make(chan struct{}, readyCapacity),
		taskWakeCh:             make(chan struct{}, 1),
		taskFeederCtx:          taskFeederCtx,
		cancelTaskFeeder:       cancelTaskFeeder,
		lifecycleCtx:           lifecycleCtx,
		cancelLifecycle:        cancelLifecycle,
		ingestQueue:            make(chan IngestPayload, 1000),
		ingestCtx:              ingestCtx,
		cancelIngest:           cancelIngest,
		logLevel:               cfg.LogLevel,
		eventLog:               cfg.EventLog,
		skipDupByHash:          cfg.SkipDupByHash,
		taskLeases:             make(map[string]AdmissionLease),
		memoryPressure:         MemoryPressureState{EnterPercent: 90, ResumePercent: 82},
		parkLogReasons:         make(map[string]time.Time),
		arenaPool:              NewShmArenaPool(cfg.EnableVirtualLock),
		statsTracker:           statsTracker,
		cpuDaemonPool:          cpuDaemonPool,
		gpuDaemonPool:          gpuDaemonPool,
		demucsPool:             demucsPool,
		demucsScheduler:        demucsScheduler,
		gpuArbiter:             NewGPUArbiter(),
		sysObserver:            observer,
		clock:                  clock,
		telemetrySink:          telemetry,
	}
}

func (d *Dispatcher) getLogLevel() LogLevel {
	d.configMu.RLock()
	defer d.configMu.RUnlock()
	return d.logLevel
}

func (d *Dispatcher) LogDebug(format string, v ...interface{}) {
	if d.getLogLevel() <= LevelDebug {
		log.Printf(format, v...)
	}
}

func (d *Dispatcher) LogInfo(format string, v ...interface{}) {
	if d.getLogLevel() <= LevelInfo {
		log.Printf(format, v...)
	}
}

func (d *Dispatcher) LogWarn(format string, v ...interface{}) {
	msg := fmt.Sprintf(format, v...)
	if d.getLogLevel() <= LevelWarn {
		log.Printf("%s[WARN] %s%s\n", logger.ColorYellow, msg, logger.ColorReset)
	}
	if d.eventLog != nil {
		_ = d.eventLog.Warning(1001, msg)
	}
}

func (d *Dispatcher) LogError(format string, v ...interface{}) {
	msg := fmt.Sprintf(format, v...)
	if d.getLogLevel() <= LevelError {
		log.Printf("%s[ERROR] %s%s\n", logger.ColorRed, msg, logger.ColorReset)
	}
	if d.eventLog != nil {
		_ = d.eventLog.Error(1002, msg)
	}
	d.telemetry().IncError()
}

// Start spawns background metric collectors, worker pools, and task consumers.
// SideEffectFn: Start
func (d *Dispatcher) Start() {
	cfg := d.GetConfig()
	bgCtx := d.lifecycleCtx
	if bgCtx == nil {
		bgCtx = context.Background()
	}
	if d.statsTracker != nil {
		d.statsTracker.StartSystemResourceCollector(bgCtx, cfg.QueueDir, 5*time.Second)
	}
	if d.demucsScheduler != nil {
		d.demucsScheduler.StartAdaptiveLoop(bgCtx, 2*time.Second)
	}
	if d.cpuDaemonPool != nil {
		go func() {
			ctx, cancel := context.WithTimeout(bgCtx, 60*time.Second)
			defer cancel()
			_ = d.cpuDaemonPool.Prewarm(ctx, 1)
		}()
	}
	if d.demucsPool != nil {
		go func() {
			ctx, cancel := context.WithTimeout(bgCtx, 60*time.Second)
			defer cancel()
			_ = d.demucsPool.Prewarm(ctx, 1)
		}()
	}

	// 独立した非同期 IngestWorker を起動いたしますわ（Compute と IO の完全分離）
	d.ingestWg.Add(1)
	go d.ingestWorker()

	// SQLiteを受付Queueとして使い、メモリQueueには実行可能な少量だけを
	// Feederが補充します。これにより大規模受付がWorkerの処理速度に拘束されません。
	d.taskFeederWg.Add(1)
	go d.taskFeeder()

	for i := 1; i <= cfg.NumWorkers; i++ {
		d.wg.Add(1)
		go d.worker(i)
	}
	d.notifyTaskFeeder()
}

// Enqueue durably registers a task before returning. The in-memory channel is
// filled asynchronously by taskFeeder and is never the acceptance boundary.
func (d *Dispatcher) Enqueue(task TaskPayload) error {
	_, err := d.EnqueueDurable(task)
	return err
}

// EnqueueDurable returns false when the task was already completed, active, or
// durably queued. The payload is stored before the caller acknowledges intake.
func (d *Dispatcher) EnqueueDurable(task TaskPayload) (bool, error) {
	var err error
	task, err = taskWithActualFileSize(task)
	if err != nil {
		return false, err
	}
	planned, err := d.prepareAnalysisTasks(d.currentExecutionContext(), []TaskPayload{task})
	if err != nil {
		return false, fmt.Errorf("preflight failed: %w", err)
	}
	if len(planned) == 0 {
		return false, nil
	}
	p := planned[0]

	payloadJSON, err := json.Marshal(p)
	if err != nil {
		return false, fmt.Errorf("failed to serialize task payload for %s track %d: %w", p.FlacPath, p.TrackNumber, err)
	}

	shouldRun, err := d.db.CheckOrInsertRequiredAnalysisWithRequeue(
		p.FlacPath,
		p.TrackNumber,
		string(payloadJSON),
		p.Force,
		p.AnalysisDecision != Skip,
	)
	if err != nil {
		return false, err
	}
	if shouldRun {
		sequence := d.queueIntakeSequence.Add(1)
		label := taskQueueLabel(p)
		waiting, countErr := d.db.CountWaitingTasks()
		if countErr != nil {
			d.LogWarn("[TaskQueue] Queued #%d; durable waiting count unavailable: %v: %q", sequence, countErr, label)
		} else {
			d.publishQueueLength(int(waiting))
			d.LogInfo("[TaskQueue] Queued #%d; durable waiting=%d: %q", sequence, waiting, label)
		}
		d.notifyTaskFeeder()
	}
	return shouldRun, nil
}

// EnqueueDurableBatch atomically checks or inserts a batch of tasks.
func (d *Dispatcher) EnqueueDurableBatch(tasks []TaskPayload) ([]bool, error) {
	if len(tasks) == 0 {
		return nil, nil
	}
	sizedTasks := make([]TaskPayload, len(tasks))
	for i, task := range tasks {
		sized, err := taskWithActualFileSize(task)
		if err != nil {
			return nil, err
		}
		sizedTasks[i] = sized
	}
	planned, err := d.prepareAnalysisTasks(d.currentExecutionContext(), sizedTasks)
	if err != nil {
		return nil, fmt.Errorf("preflight failed: %w", err)
	}

	var batch []state.CheckOrInsertTask
	for _, task := range planned {
		payloadJSON, err := json.Marshal(task)
		if err != nil {
			return nil, fmt.Errorf("failed to serialize task payload for %s track %d: %w", task.FlacPath, task.TrackNumber, err)
		}
		batch = append(batch, state.CheckOrInsertTask{
			FilePath:         task.FlacPath,
			TrackNumber:      task.TrackNumber,
			PayloadJSON:      string(payloadJSON),
			Force:            task.Force,
			RequeueCompleted: task.AnalysisDecision != Skip,
		})
	}

	results, err := d.db.CheckOrInsertBatch(batch)
	if err != nil {
		return nil, err
	}

	var waiting int64
	var countErr error
	hasQueued := false
	for _, shouldRun := range results {
		if shouldRun {
			hasQueued = true
			break
		}
	}
	if hasQueued {
		waiting, countErr = d.db.CountWaitingTasks()
		if countErr == nil {
			d.publishQueueLength(int(waiting))
		}
	}

	for i, shouldRun := range results {
		if shouldRun {
			task := planned[i]
			sequence := d.queueIntakeSequence.Add(1)
			label := taskQueueLabel(task)
			if countErr != nil {
				d.LogWarn("[TaskQueue] Queued #%d; durable waiting count unavailable: %v: %q", sequence, countErr, label)
			} else {
				d.LogInfo("[TaskQueue] Queued #%d; durable waiting=%d: %q", sequence, waiting, label)
			}
			d.notifyTaskFeeder()
		}
	}
	return results, nil
}

func taskWithActualFileSize(task TaskPayload) (TaskPayload, error) {
	if strings.TrimSpace(task.FlacPath) == "" {
		return TaskPayload{}, fmt.Errorf("cannot determine file size for empty FLAC path")
	}
	info, err := os.Stat(task.FlacPath)
	if err != nil {
		return TaskPayload{}, fmt.Errorf("stat FLAC file %s for queue ordering: %w", task.FlacPath, err)
	}
	if info.IsDir() {
		return TaskPayload{}, fmt.Errorf("stat FLAC file %s for queue ordering: path is a directory", task.FlacPath)
	}
	task.FileSize = info.Size()
	return task, nil
}

func taskQueueLabel(task TaskPayload) string {
	name := strings.TrimSpace(task.Title)
	if name == "" {
		name = filepath.Base(task.FlacPath)
	}
	return fmt.Sprintf("%s (Track %d)", name, task.TrackNumber)
}

// RegisterFileTracks registers the number of tracks expected for a FLAC file to measure overall file duration.
func (d *Dispatcher) RegisterFileTracks(filePath string, totalTracks int) {
	if d.statsTracker != nil {
		d.statsTracker.RegisterFileTracks(filePath, totalTracks)
	}
}

// GetStatsTracker returns the internal stats tracker instance.
func (d *Dispatcher) GetStatsTracker() *StatsTracker {
	return d.statsTracker
}

// Stop initiates a clean 3-phase shutdown sequence.
// SideEffectFn: Stop
func (d *Dispatcher) Stop() {
	if d.cancelLifecycle != nil {
		d.cancelLifecycle()
	}
	if d.cancelTaskFeeder != nil {
		d.cancelTaskFeeder()
	}
	d.taskFeederWg.Wait()

	// Phase 1: 解析ワーカーキューを閉じ、全解析ワーカーの完了を待機
	close(d.taskQueue)
	d.wg.Wait()

	// Phase 2: Ingest キューを閉じ、非同期 IngestWorker の完了を待機
	close(d.ingestQueue)
	d.ingestWg.Wait()
	d.cancelIngest()

	// Phase 3: 全ての後続処理完了後にプールおよび DB コネクションを破棄
	if d.cpuDaemonPool != nil {
		_ = d.cpuDaemonPool.Close()
	}
	if d.gpuDaemonPool != nil {
		_ = d.gpuDaemonPool.Close()
	}
	if d.demucsPool != nil {
		_ = d.demucsPool.Close()
	}
	if d.arenaPool != nil {
		d.arenaPool.Close()
	}
	if d.catalogRepo != nil {
		_ = d.catalogRepo.Close()
	} else if d.pgDB != nil {
		_ = d.pgDB.Close()
	}
}

func (d *Dispatcher) failTask(task TaskPayload, errMsg string) {
	d.LogError("[Dispatcher] Task Failed: %s (Track %d) -> %s", task.FlacPath, task.TrackNumber, errMsg)
	d.db.UpdateStatus(task.FlacPath, task.TrackNumber, state.StatusFailed, errMsg)
	d.telemetry().RecordTaskOutcome(metrics.TaskOutcomeError)
}

func (d *Dispatcher) worker(id int) {
	defer d.wg.Done()

	for {
		select {
		case <-d.taskFeederCtx.Done():
			return
		case d.workerReadyCh <- struct{}{}:
		}

		task, ok := <-d.taskQueue
		if !ok {
			return
		}
		atomic.AddInt32(&d.activeTaskCount, 1)
		func() {
			defer atomic.AddInt32(&d.activeTaskCount, -1)

			// The feeder has already planned and atomically reserved every
			// resource. Workers never sleep while holding a claimed task.
			if d.executeTaskFn != nil {
				d.executeTaskFn(id, task)
			} else {
				d.executeTaskPipeline(id, task)
			}
		}()
	}
}
