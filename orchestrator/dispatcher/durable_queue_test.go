package dispatcher

import (
	"context"
	"fmt"
	"path/filepath"
	"testing"
	"time"

	"flac_analyzer/orchestrator/state"
)

func TestFillTaskQueueBreaksOnGatekeeperNoGoAndTrimsIdleGPUDaemon(t *testing.T) {
	db, err := state.InitDB(filepath.Join(t.TempDir(), "orchestrator.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	for i := 1; i <= 20; i++ {
		path := fmt.Sprintf("C:/music/vram-%02d.flac", i)
		payload := fmt.Sprintf(`{"flacPath":%q,"trackNumber":1,"fileSize":%d}`, path, 1000+i)
		if _, err := db.CheckOrInsertWithPayload(path, 1, payload, false); err != nil {
			t.Fatal(err)
		}
	}

	gpuPool := NewWorkerDaemonPool(1, "", "", nil, nil, WorkerDaemonRoleFeatureGPU)
	idleGPU := &WorkerDaemonClient{}
	gpuPool.allDaemons = append(gpuPool.allDaemons, idleGPU)
	gpuPool.daemons <- idleGPU

	reserveCalls := 0
	d := &Dispatcher{
		config:         Config{GatekeeperRetryDelaySec: 20},
		db:             db,
		taskQueue:      make(chan TaskPayload, 4),
		taskFeederCtx:  context.Background(),
		parkLogReasons: make(map[string]time.Time),
		gpuDaemonPool:  gpuPool,
		prepareAnalysisFn: func(_ context.Context, tasks []TaskPayload) ([]TaskPayload, error) {
			for i := range tasks {
				tasks[i].AnalysisDecision = FullAnalysis
			}
			return tasks, nil
		},
		reserveTaskFn: func(TaskPayload) (AdmissionLease, error) {
			reserveCalls++
			return AdmissionLease{}, fmt.Errorf("%w: Available VRAM (1.26 GB) < Required (1.50 GB)", ErrGatekeeperNoGo)
		},
	}

	remainingReady := d.fillTaskQueue(4)
	if remainingReady != 4 {
		t.Fatalf("remainingReady=%d, want 4", remainingReady)
	}
	if reserveCalls != 1 {
		t.Fatalf("reserveCalls=%d, want 1 (must break immediately on Gatekeeper NOGO)", reserveCalls)
	}
	if !idleGPU.closed {
		t.Fatal("idle GPU daemon was not trimmed on Gatekeeper NOGO")
	}
	if len(gpuPool.allDaemons) != 0 {
		t.Fatalf("gpuPool retained %d daemons, want 0", len(gpuPool.allDaemons))
	}

	// Verify only 1 task was parked and the other 19 remain PENDING.
	first, err := db.GetTaskState("C:/music/vram-01.flac", 1)
	if err != nil || first.Status != state.StatusFailedMaybeRetry {
		t.Fatalf("first task state=%+v err=%v, want FAILED_MAYBE_RETRY", first, err)
	}
	second, err := db.GetTaskState("C:/music/vram-02.flac", 1)
	if err != nil || second.Status != state.StatusPending {
		t.Fatalf("second task state=%+v err=%v, want PENDING", second, err)
	}
}

func TestFillTaskQueueBoundsNonGatekeeperDeferralsAndTrimsWhenIdle(t *testing.T) {
	db, err := state.InitDB(filepath.Join(t.TempDir(), "orchestrator.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()

	for i := 1; i <= 20; i++ {
		path := fmt.Sprintf("C:/music/defer-%02d.flac", i)
		payload := fmt.Sprintf(`{"flacPath":%q,"trackNumber":1,"fileSize":%d}`, path, 1000+i)
		if _, err := db.CheckOrInsertWithPayload(path, 1, payload, false); err != nil {
			t.Fatal(err)
		}
	}

	gpuPool := NewWorkerDaemonPool(1, "", "", nil, nil, WorkerDaemonRoleFeatureGPU)
	idleGPU := &WorkerDaemonClient{}
	gpuPool.allDaemons = append(gpuPool.allDaemons, idleGPU)
	gpuPool.daemons <- idleGPU

	reserveCalls := 0
	d := &Dispatcher{
		config:         Config{GatekeeperRetryDelaySec: 20},
		db:             db,
		taskQueue:      make(chan TaskPayload, 4),
		taskFeederCtx:  context.Background(),
		parkLogReasons: make(map[string]time.Time),
		gpuDaemonPool:  gpuPool,
		prepareAnalysisFn: func(_ context.Context, tasks []TaskPayload) ([]TaskPayload, error) {
			for i := range tasks {
				tasks[i].AnalysisDecision = FullAnalysis
			}
			return tasks, nil
		},
		reserveTaskFn: func(TaskPayload) (AdmissionLease, error) {
			reserveCalls++
			return AdmissionLease{}, ErrAdmissionUnavailable
		},
	}

	remainingReady := d.fillTaskQueue(2)
	if remainingReady != 2 {
		t.Fatalf("remainingReady=%d, want 2", remainingReady)
	}
	if reserveCalls != 4 {
		t.Fatalf("reserveCalls=%d, want 4 (maxDeferredPerPass floor)", reserveCalls)
	}
	if !idleGPU.closed {
		t.Fatal("idle GPU daemon was not trimmed after bounded deferral pass when idle")
	}
}
