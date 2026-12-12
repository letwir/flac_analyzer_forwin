package dispatcher

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"flac_analyzer/orchestrator/metrics"
	"flac_analyzer/orchestrator/state"

	"github.com/prometheus/client_golang/prometheus/testutil"
)

func TestDurableQueuePublishesWaitingCountToAnalyzerQueueLength(t *testing.T) {
	tmpDir := t.TempDir()
	db, err := state.InitDB(filepath.Join(tmpDir, "queue_metrics.db"))
	if err != nil {
		t.Fatalf("InitDB failed: %v", err)
	}
	defer db.Close()

	st := NewStatsTracker()
	st.avgTaskDurationSec = 10.0

	d := &Dispatcher{
		db:           db,
		statsTracker: st,
		taskWakeCh:   make(chan struct{}, 1),
		prepareAnalysisFn: func(_ context.Context, tasks []TaskPayload) ([]TaskPayload, error) {
			out := make([]TaskPayload, len(tasks))
			for i, task := range tasks {
				task.AnalysisDecision = FullAnalysis
				out[i] = task
			}
			return out, nil
		},
	}

	paths := make([]string, 3)
	for i := range paths {
		p := filepath.Join(tmpDir, "track_"+string(rune('1'+i))+".flac")
		if err := os.WriteFile(p, []byte("fakeflac"), 0o644); err != nil {
			t.Fatalf("write fixture %s: %v", p, err)
		}
		paths[i] = p
		queued, err := d.EnqueueDurable(TaskPayload{FlacPath: p, TrackNumber: 1})
		if err != nil || !queued {
			t.Fatalf("EnqueueDurable(%s) queued=%v err=%v", p, queued, err)
		}
	}

	if got := testutil.ToFloat64(metrics.AnalyzerQueueLength); got != 3.0 {
		t.Fatalf("expected analyzer_queue_length=3 after 3 enqueues, got %v", got)
	}
	if got := testutil.ToFloat64(metrics.AnalyzerEtaSeconds); got != 30.0 {
		t.Fatalf("expected analyzer_eta_seconds=30, got %v", got)
	}

	// Transition one task to RUNNING; remaining durable waiting count must be 2 (never 0).
	if err := db.UpdateStatus(paths[0], 1, state.StatusRunning, ""); err != nil {
		t.Fatalf("UpdateStatus RUNNING: %v", err)
	}
	if err := db.Flush(); err != nil {
		t.Fatalf("Flush: %v", err)
	}
	d.refreshQueueLengthMetric()

	if got := testutil.ToFloat64(metrics.AnalyzerQueueLength); got != 2.0 {
		t.Fatalf("expected analyzer_queue_length=2 with 1 running and 2 pending, got %v", got)
	}
	if got := testutil.ToFloat64(metrics.AnalyzerEtaSeconds); got != 20.0 {
		t.Fatalf("expected analyzer_eta_seconds=20, got %v", got)
	}
}
