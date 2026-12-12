package metrics

// TaskOutcome enumerates the canonical status labels emitted to analyzer_tasks_total.
// Using a typed enum prevents label drift such as "failed" vs "error".
type TaskOutcome string

const (
	TaskOutcomeSuccess      TaskOutcome = "success"
	TaskOutcomeError        TaskOutcome = "error"
	TaskOutcomeRetryPending TaskOutcome = "retry_pending"
	TaskOutcomeOOMFailed    TaskOutcome = "oom_failed"
	TaskOutcomeSkipped      TaskOutcome = "skipped"
)

// TelemetrySink is the metrics emission port injected into Dispatcher and pipeline components.
type TelemetrySink interface {
	RecordTaskOutcome(outcome TaskOutcome)
	IncError()
	SetQueueLength(length int)
}

// PrometheusTelemetrySink is the production TelemetrySink backed by Prometheus collectors.
type PrometheusTelemetrySink struct{}

// NewPrometheusTelemetrySink returns the default Prometheus-backed TelemetrySink.
func NewPrometheusTelemetrySink() TelemetrySink {
	return PrometheusTelemetrySink{}
}

func (PrometheusTelemetrySink) RecordTaskOutcome(outcome TaskOutcome) {
	if outcome == "" {
		outcome = TaskOutcomeError
	}
	AnalyzerTasksTotal.WithLabelValues(string(outcome)).Inc()
}

func (PrometheusTelemetrySink) IncError() {
	AnalyzerErrorsTotal.Inc()
}

func (PrometheusTelemetrySink) SetQueueLength(length int) {
	AnalyzerQueueLength.Set(float64(length))
}

// NoopTelemetrySink discards telemetry emissions (useful for pure unit tests).
type NoopTelemetrySink struct{}

func (NoopTelemetrySink) RecordTaskOutcome(TaskOutcome) {}
func (NoopTelemetrySink) IncError()                     {}
func (NoopTelemetrySink) SetQueueLength(int)            {}
