package dispatcher

import (
	"context"
	"fmt"
	"path/filepath"
	"sync"
	"testing"

	"flac_analyzer/orchestrator/metrics"
	"flac_analyzer/orchestrator/state"
)

type spyTelemetrySink struct {
	mu          sync.Mutex
	outcomes    []metrics.TaskOutcome
	errors      int
	queueLength int
}

func (s *spyTelemetrySink) RecordTaskOutcome(outcome metrics.TaskOutcome) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.outcomes = append(s.outcomes, outcome)
}

func (s *spyTelemetrySink) IncError() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.errors++
}

func (s *spyTelemetrySink) SetQueueLength(length int) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.queueLength = length
}

func TestDispatcherTelemetryUsesCanonicalErrorLabel(t *testing.T) {
	db, err := state.InitDB(filepath.Join(t.TempDir(), "telemetry.db"))
	if err != nil {
		t.Fatalf("InitDB: %v", err)
	}
	defer db.Close()

	if _, err := db.CheckOrInsertWithPayload("/oversized.flac", 1, `{"flacPath":"/oversized.flac","trackNumber":1}`, false); err != nil {
		t.Fatalf("seed row: %v", err)
	}

	spy := &spyTelemetrySink{}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	d := &Dispatcher{
		db:            db,
		taskQueue:     make(chan TaskPayload, 1),
		taskFeederCtx: ctx,
		telemetrySink: spy,
		prepareAnalysisFn: func(_ context.Context, tasks []TaskPayload) ([]TaskPayload, error) {
			tasks[0].AnalysisDecision = FullAnalysis
			return tasks, nil
		},
		reserveTaskFn: func(TaskPayload) (AdmissionLease, error) {
			return AdmissionLease{}, fmt.Errorf("too big: %w", ErrPermanentBudgetExcess)
		},
	}

	// Permanent budget excess must record canonical TaskOutcomeError ("error"), never "failed".
	d.fillTaskQueue(1)

	spy.mu.Lock()
	defer spy.mu.Unlock()
	if len(spy.outcomes) != 1 || spy.outcomes[0] != metrics.TaskOutcomeError {
		t.Fatalf("recorded outcomes = %v, want [%q]", spy.outcomes, metrics.TaskOutcomeError)
	}
}
