// Package dispatcher provides actors, worker pool coordination, and IO monad execution.
// Mor: (WorkerID, TaskPayload) -> PipelineExecution (IO Monad)
package dispatcher

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	"flac_analyzer/orchestrator/logger"
	"flac_analyzer/orchestrator/metrics"
	"flac_analyzer/orchestrator/state"
)

// executeTaskPipeline executes the full sequential DSP pipeline for a single track:
// Gatekeeper -> HashCheck -> Demucs (SHM/Disk) -> Feature Extract (Daemon) -> Tagging -> Ingest Queue
// SideEffectFn: executeTaskPipeline (IO Monad)
func (d *Dispatcher) executeTaskPipeline(id int, task TaskPayload) {
	d.executeTaskPipelineWithMode(id, task, false)
}

func (d *Dispatcher) executeTaskPipelineWithMode(id int, task TaskPayload, synchronousIngest bool) {
	taskStartTime := time.Now()
	taskSuccess := false
	var arenaSet *WorkerArenaSet
	var trackHash string
	centralLease, centrallyAdmitted := d.takeTaskAdmission(task)
	d.inFlightMutex.Lock()
	admission, admitted := d.ramAdmissions[admissionKey(task)]
	d.inFlightMutex.Unlock()
	defer func() {
		if d.statsTracker != nil {
			d.statsTracker.RecordTaskCompletion(task.FlacPath, time.Since(taskStartTime), taskSuccess)
		}
		d.refreshQueueLengthMetric()
	}()
	defer func() {
		cleanupErr := cleanupThenRelease(func() error {
			return cleanupTaskResources(trackHash, &arenaSet)
		}, func() {
			if admitted {
				d.releaseRamAdmission(task, admission)
			}
			if centrallyAdmitted {
				d.releaseTaskAdmission(task, centralLease)
			}
		})
		if cleanupErr != nil {
			d.LogError("[W-%d] task storage cleanup failed: %v", id, cleanupErr)
			taskSuccess = false
			d.failTask(task, fmt.Sprintf("task storage cleanup failed: %v", cleanupErr))
		}
	}()

	metrics.AnalyzerActiveWorkers.Inc()
	defer metrics.AnalyzerActiveWorkers.Dec()

	currentCfg := d.GetConfig()
	executionPlan, err := BuildAnalysisExecutionPlan(task.AnalysisDecision)
	if err != nil || executionPlan.Decision == Skip {
		d.failTask(task, fmt.Sprintf("invalid analysis execution plan: %v", err))
		return
	}
	if !admitted {
		d.failTask(task, "missing Gatekeeper RAM admission")
		return
	}
	storageMode := admission.storageMode

	d.LogInfo("[W-%d] [IO Monad] Starting processing (%s mode): %s (Track %d)", id, storageMode, task.FlacPath, task.TrackNumber)
	d.db.UpdateStatus(task.FlacPath, task.TrackNumber, state.StatusRunning, "")

	stems := stemsForAnalysisPlan(executionPlan)

	// 1. Hash Calculation & Duplicate Detection
	// Existing incomplete rows must follow their MixOnly/StemsOnly/FullAnalysis plan.
	// For rows absent by filepath at preflight (e.g. renamed files), lookup by audio_hash:
	// skip only if the existing row is complete under current schema; otherwise attach
	// the existing row guard so guarded UPDATE upgrades it cleanly without insert conflict.
	if currentCfg.SkipDupByHash && !task.Force && task.AnalysisRowID == 0 {
		isDup, computedHash, existingSnap, hashErr := d.checkDuplicateHash(id, task)
		if hashErr != nil {
			d.failTask(task, hashErr.Error())
			return
		}
		trackHash = computedHash
		if isDup {
			d.LogInfo("[W-%d] [IO Monad] Skip processing: Hash %s already complete (schema v%d) in PostgreSQL", id, trackHash, AnalysisSchemaVersion)
			d.db.UpdateStatus(task.FlacPath, task.TrackNumber, state.StatusCompleted, "")
			metrics.AnalyzerTasksTotal.WithLabelValues("success").Inc()
			taskSuccess = true
			return
		}
		if existingSnap.Exists {
			decision := DecideAnalysis(existingSnap)
			if decision.Decision != Skip {
				task.AnalysisDecision = decision.Decision
				task.AnalysisRowID = existingSnap.RowID
				task.AnalysisRowVersion = existingSnap.RowVersion
				task.AnalysisAudioHash = existingSnap.AudioHash
				if updatedPlan, planErr := BuildAnalysisExecutionPlan(task.AnalysisDecision); planErr == nil {
					executionPlan = updatedPlan
					stems = stemsForAnalysisPlan(executionPlan)
				}
				d.LogInfo("[W-%d] [IO Monad] Hash %s matched legacy/incomplete row id=%d (%s); upgrading via %s",
					id, trackHash, existingSnap.RowID, decision.Reason, task.AnalysisDecision)
			}
		}
	}

	cacheDir := filepath.Join(os.TempDir(), "flac_analyzer_cache", trackHash)
	if storageMode == StorageModeDisk {
		if err := os.MkdirAll(cacheDir, 0755); err != nil {
			d.failTask(task, fmt.Sprintf("Failed to create disk cache dir: %v", err))
			return
		}
		d.LogInfo("[W-%d] [DiskMode] Using SSD temp directory for stem spooling: %s", id, cacheDir)
	}

	// 2. Demucs Separation Stage (SHM/Disk)
	var demucsStems map[string]StemInfo
	var demucsSR int
	var computedHash string
	var wavefrontFeatures *FeatureOutputs
	var demucsErr error
	if executionPlan.Decision == MixOnly {
		computedHash, wavefrontFeatures, arenaSet, demucsErr = d.executeMixOnlyStage(id, task, storageMode, cacheDir, currentCfg)
	} else {
		computedHash, demucsSR, demucsStems, arenaSet, wavefrontFeatures, demucsErr = d.executeDemucsStage(id, task, storageMode, cacheDir, currentCfg, stems)
	}
	if demucsErr != nil {
		if errors.Is(demucsErr, ErrRetryableTimeout) {
			d.LogWarn("[W-%d] Task Retryable: %s (Track %d) -> %s", id, task.FlacPath, task.TrackNumber, demucsErr.Error())
			d.db.UpdateStatus(task.FlacPath, task.TrackNumber, state.StatusFailedMaybeRetry, demucsErr.Error())
			metrics.AnalyzerTasksTotal.WithLabelValues("retry_pending").Inc()
		} else {
			d.failTask(task, demucsErr.Error())
		}
		return
	}
	if trackHash == "" {
		trackHash = computedHash
	}
	if task.RepairRecordID > 0 && trackHash != task.RepairAudioHash {
		d.failTask(task, "Repair refused: audio hash differs from the selected DB record")
		return
	}

	// 3. Feature Extraction Stage (Daemon)
	feats := wavefrontFeatures
	if feats == nil {
		var featErr error
		feats, featErr = d.executeFeaturesStage(demucsSR, trackHash, demucsStems, arenaSet, storageMode, task, currentCfg)
		if featErr != nil {
			d.failTask(task, featErr.Error())
			return
		}
	} else if feats.HarmonicsOut == "" && len(demucsStems) > 0 && d.cpuDaemonPool != nil {
		timeoutDur := ComputeAdaptiveTimeoutPure(
			task,
			currentCfg.FeatureExtractTimeoutSec,
			currentCfg.AdaptiveTimeoutRatio,
			currentCfg.MaxAdaptiveTimeoutSec,
		)
		harmCtx, harmCancel := context.WithTimeout(d.currentExecutionContext(), timeoutDur)
		harmOut, harmErr := d.executeHarmonicsStage(harmCtx, demucsSR, trackHash, demucsStems)
		harmCancel()
		if harmErr != nil {
			d.failTask(task, harmErr.Error())
			return
		}
		feats.HarmonicsOut = harmOut
	}
	// Feature extraction has closed its read handles, so release the producer
	// mappings before tagging and ingestion continue.
	if arenaSet != nil {
		if err := arenaSet.Close(); err != nil {
			d.failTask(task, fmt.Sprintf("close feature SHM: %v", err))
			return
		}
		arenaSet = nil
	}
	if err := cleanupCache(trackHash); err != nil {
		d.failTask(task, fmt.Sprintf("remove task cache: %v", err))
		return
	}

	// 4. Tagging & Queue Output Stage
	if err := d.executeTaggerStage(id, task, trackHash, feats); err != nil {
		d.failTask(task, err.Error())
		return
	}

	// 5. Decoupled Asynchronous DB Ingestion
	ingestPayload := IngestPayload{
		TrackHash:     trackHash,
		Task:          task,
		LibrosaJSON:   json.RawMessage(feats.LibOut),
		EssentiaJSON:  json.RawMessage(feats.EssOut),
		TensorJSON:    json.RawMessage(feats.TensorOut),
		HarmonicsJSON: json.RawMessage(feats.HarmonicsOut),
	}

	if synchronousIngest {
		d.processIngestPayloadComplex(ingestPayload)
		d.LogInfo("[W-%d] Compute & tagging completed; synchronous DB ingest processing returned: %q", id, taskQueueLabel(task))
	} else {
		d.ingestQueue <- ingestPayload
		d.LogInfo("[W-%d] Compute & tagging completed; sent to DB ingest queue: %q", id, taskQueueLabel(task))
	}
	taskSuccess = true
}

func cleanupTaskResources(trackHash string, arenaSet **WorkerArenaSet) error {
	var cleanupErrs []error
	if arenaSet != nil && *arenaSet != nil {
		if err := (*arenaSet).Close(); err != nil {
			cleanupErrs = append(cleanupErrs, err)
		}
		*arenaSet = nil
	}
	if err := cleanupCache(trackHash); err != nil {
		cleanupErrs = append(cleanupErrs, err)
	}
	return errors.Join(cleanupErrs...)
}

// checkDuplicateHash determines if the track audio hash already has a complete
// current-schema row in PostgreSQL, and returns any incomplete existing row snapshot
// so renamed legacy rows can be upgraded in place.
func (d *Dispatcher) checkDuplicateHash(id int, task TaskPayload) (bool, string, AnalysisSnapshot, error) {
	hashStageStart := time.Now()
	isSingleTrack := task.StartSample == 0 && (task.EndSample <= 0 || task.EndSample == task.FileSize)
	var trackHash string

	if isSingleTrack {
		if fastMD5, err := ExtractFlacStreaminfoMD5(task.FlacPath); err == nil && fastMD5 != "" {
			trackHash = fastMD5
			d.LogDebug("[W-%d] [FastPath] Extracted STREAMINFO MD5 directly: %s", id, trackHash)
		}
	}

	if trackHash == "" {
		endSampleParam := task.EndSample
		if endSampleParam == 0 {
			endSampleParam = -1
		}
		out, scriptErr := d.runPythonScript(filepath.Join("worker", "worker_hash.py"), []string{
			"--flac-path", task.FlacPath,
			"--start-sample", fmt.Sprintf("%d", task.StartSample),
			"--end-sample", fmt.Sprintf("%d", endSampleParam),
		}, id, "HashCheck", logger.ColorCyan, true)

		if scriptErr != nil {
			return false, "", AnalysisSnapshot{}, fmt.Errorf("hash calculation failed via worker_hash.py: %w", scriptErr)
		}

		var hashResp struct {
			Status    string             `json:"status"`
			AudioHash string             `json:"audio_hash"`
			Profile   map[string]float64 `json:"profile"`
			Message   string             `json:"message"`
		}
		if parseErr := json.Unmarshal([]byte(strings.TrimSpace(out)), &hashResp); parseErr != nil {
			return false, "", AnalysisSnapshot{}, fmt.Errorf("failed to parse worker_hash output: %w, output: %s", parseErr, out)
		}
		if hashResp.Status != "success" {
			return false, "", AnalysisSnapshot{}, fmt.Errorf("worker_hash reported failure: %s", hashResp.Message)
		}
		if hashResp.AudioHash == "" {
			return false, "", AnalysisSnapshot{}, fmt.Errorf("worker_hash returned empty hash")
		}
		if !isHex32(hashResp.AudioHash) {
			return false, "", AnalysisSnapshot{}, fmt.Errorf("worker_hash returned invalid hash (not 32 hex): %s", hashResp.AudioHash)
		}

		trackHash = hashResp.AudioHash
		if d.statsTracker != nil && hashResp.Profile != nil {
			for step, dur := range hashResp.Profile {
				d.statsTracker.RecordPythonStepDuration("worker_hash", step, dur)
			}
		}
	}

	if d.statsTracker != nil {
		d.statsTracker.RecordStageDuration("hash_check", time.Since(hashStageStart))
	}

	snap, dbErr := d.LookupAnalysisSnapshotByHash(trackHash)
	if dbErr != nil {
		d.LogWarn("[W-%d] Go PostgreSQL check error, trying ingester fallback: %v", id, dbErr)
		checkOut, err := d.runPythonScript("ingester.py", []string{
			"--flac-path", task.FlacPath,
			"--json-path", "dummy",
			"--track-hash", trackHash,
			"--check-hash",
		}, id, "DBCheck", logger.ColorGreen, true)
		if err == nil {
			var checkMeta struct {
				Exists bool `json:"exists"`
			}
			if parseErr := json.Unmarshal([]byte(strings.TrimSpace(checkOut)), &checkMeta); parseErr == nil {
				return checkMeta.Exists, trackHash, AnalysisSnapshot{}, nil
			}
		}
		return false, trackHash, AnalysisSnapshot{}, nil
	}

	isComplete := snap.Exists && DecideAnalysis(snap).Decision == Skip
	return isComplete, trackHash, snap, nil
}

// isHex32 validates that s is exactly 32 lowercase hexadecimal characters (MD5).
func isHex32(s string) bool {
	if len(s) != 32 {
		return false
	}
	for _, c := range s {
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')) {
			return false
		}
	}
	return true
}
