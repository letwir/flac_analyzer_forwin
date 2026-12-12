package dispatcher

import (
	"encoding/json"
	"fmt"
	"testing"
	"time"
)

func TestDecideAnalysisTable(t *testing.T) {
	now := time.Now()
	completeFeatures := `{"mix":{"bpm":120},"demucs":{"bass":{"rms":1},"drums":{"rms":1},"vocals":{"rms":1},"other":{"rms":1},"guitar":{"rms":1},"piano":{"rms":1}}}`
	withoutMix := `{"demucs":{"bass":{"rms":1},"drums":{"rms":1},"vocals":{"rms":1},"other":{"rms":1},"guitar":{"rms":1},"piano":{"rms":1}}}`
	withoutStems := `{"mix":{"bpm":120}}`
	validMeta := fmt.Sprintf(`{"analysis_schema_version":%d}`, AnalysisSchemaVersion)
	prevMeta := fmt.Sprintf(`{"analysis_schema_version":%d}`, AnalysisSchemaVersion-1)
	validPredictions := `{"genre":0.9}`
	validHarmonics := fmt.Sprintf(`{"schema_version":%q,"summary":{"harmonic_surprise_idyom":2.1}}`, RequiredHarmonicsSchemaVersion)
	emptySummaryHarmonics := fmt.Sprintf(`{"schema_version":%q,"summary":{}}`, RequiredHarmonicsSchemaVersion)
	noSummaryHarmonics := fmt.Sprintf(`{"schema_version":%q}`, RequiredHarmonicsSchemaVersion)

	tests := []struct {
		name     string
		snapshot AnalysisSnapshot
		want     AnalysisDecision
	}{
		{name: "absent row", snapshot: AnalysisSnapshot{}, want: FullAnalysis},
		{name: "missing mix", snapshot: snapshotForTest(&now, validMeta, withoutMix, validPredictions), want: MixOnly},
		{name: "missing stems", snapshot: snapshotForTest(&now, validMeta, withoutStems, validPredictions), want: StemsOnly},
		{name: "complete current schema", snapshot: snapshotForTest(&now, validMeta, completeFeatures, validPredictions), want: Skip},
		{name: "old schema v0", snapshot: snapshotForTest(&now, `{"analysis_schema_version":0}`, completeFeatures, validPredictions), want: FullAnalysis},
		{name: "previous schema version", snapshot: snapshotForTest(&now, prevMeta, completeFeatures, validPredictions), want: FullAnalysis},
		{name: "missing harmonics", snapshot: snapshotWithHarmonicsForTest(&now, validMeta, completeFeatures, validPredictions, ""), want: FullAnalysis},
		{name: "legacy harmonics schema", snapshot: snapshotWithHarmonicsForTest(&now, validMeta, completeFeatures, validPredictions, `{"schema_version":"0.9","summary":{}}`), want: FullAnalysis},
		{name: "harmonics without summary", snapshot: snapshotWithHarmonicsForTest(&now, validMeta, completeFeatures, validPredictions, noSummaryHarmonics), want: FullAnalysis},
		{name: "empty summary harmonics valid", snapshot: snapshotWithHarmonicsForTest(&now, validMeta, completeFeatures, validPredictions, emptySummaryHarmonics), want: Skip},
		{name: "malformed JSON", snapshot: snapshotForTest(&now, validMeta, `{`, validPredictions), want: FullAnalysis},
		{name: "missing analyzed_at", snapshot: snapshotForTest(nil, validMeta, completeFeatures, validPredictions), want: FullAnalysis},
		{name: "missing predictions", snapshot: snapshotForTest(&now, validMeta, completeFeatures, `{}`), want: MixOnly},
		{name: "complete explicit harmonics", snapshot: snapshotWithHarmonicsForTest(&now, validMeta, completeFeatures, validPredictions, validHarmonics), want: Skip},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			got := DecideAnalysis(tt.snapshot)
			if got.Decision != tt.want {
				t.Fatalf("decision=%s reason=%s want=%s", got.Decision, got.Reason, tt.want)
			}
		})
	}
}

func TestValidateAnalysisDecisionRejectsUnknown(t *testing.T) {
	if err := validateAnalysisDecision(AnalysisDecision("partial")); err == nil {
		t.Fatal("expected unknown decision rejection")
	}
}

func snapshotForTest(analyzedAt *time.Time, meta, features, predictions string) AnalysisSnapshot {
	return snapshotWithHarmonicsForTest(
		analyzedAt,
		meta,
		features,
		predictions,
		fmt.Sprintf(`{"schema_version":%q,"summary":{"harmonic_surprise_idyom":2.1}}`, RequiredHarmonicsSchemaVersion),
	)
}

func snapshotWithHarmonicsForTest(analyzedAt *time.Time, meta, features, predictions, harmonics string) AnalysisSnapshot {
	var harmRaw json.RawMessage
	if harmonics != "" {
		harmRaw = json.RawMessage(harmonics)
	}
	return AnalysisSnapshot{
		Exists: true, Meta: json.RawMessage(meta), Features: json.RawMessage(features),
		Predictions: json.RawMessage(predictions), Harmonics: harmRaw, AnalyzedAt: analyzedAt, RowVersion: 42,
	}
}
