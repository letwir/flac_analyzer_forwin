package metrics

import (
	"testing"

	"github.com/prometheus/client_golang/prometheus/testutil"
)

func TestPrometheusTelemetrySinkRecordsCanonicalOutcomes(t *testing.T) {
	sink := NewPrometheusTelemetrySink()

	beforeSuccess := testutil.ToFloat64(AnalyzerTasksTotal.WithLabelValues(string(TaskOutcomeSuccess)))
	beforeError := testutil.ToFloat64(AnalyzerTasksTotal.WithLabelValues(string(TaskOutcomeError)))
	beforeRetry := testutil.ToFloat64(AnalyzerTasksTotal.WithLabelValues(string(TaskOutcomeRetryPending)))
	beforeErrors := testutil.ToFloat64(AnalyzerErrorsTotal)

	sink.RecordTaskOutcome(TaskOutcomeSuccess)
	sink.RecordTaskOutcome(TaskOutcomeError)
	sink.RecordTaskOutcome(TaskOutcomeRetryPending)
	sink.RecordTaskOutcome("") // empty defaults to TaskOutcomeError
	sink.IncError()
	sink.SetQueueLength(42)

	if got := testutil.ToFloat64(AnalyzerTasksTotal.WithLabelValues("success")); got != beforeSuccess+1 {
		t.Fatalf("success counter = %v want %v", got, beforeSuccess+1)
	}
	if got := testutil.ToFloat64(AnalyzerTasksTotal.WithLabelValues("error")); got != beforeError+2 {
		t.Fatalf("error counter = %v want %v", got, beforeError+2)
	}
	if got := testutil.ToFloat64(AnalyzerTasksTotal.WithLabelValues("retry_pending")); got != beforeRetry+1 {
		t.Fatalf("retry_pending counter = %v want %v", got, beforeRetry+1)
	}
	if got := testutil.ToFloat64(AnalyzerErrorsTotal); got != beforeErrors+1 {
		t.Fatalf("errors counter = %v want %v", got, beforeErrors+1)
	}
	if got := testutil.ToFloat64(AnalyzerQueueLength); got != 42 {
		t.Fatalf("queue length gauge = %v want 42", got)
	}
}
