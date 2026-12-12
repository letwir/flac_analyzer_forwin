package dispatcher

import (
	"context"
	"database/sql"
	"encoding/json"
	"path/filepath"
	"testing"
)

func TestMergeStereoIntoLibrosaJSON(t *testing.T) {
	libIn := `{"mix":{"scalars":{"bpm":120}},"demucs":{"guitar":{"scalars":{"rms":0.4}}}}`
	stereo := map[string]map[string]interface{}{
		"mix":    {"is_stereo": true, "lr_rms_balance_db": 0.25},
		"guitar": {"is_stereo": true, "lr_rms_balance_db": -3.1},
	}

	merged, err := mergeStereoIntoLibrosaJSON(libIn, stereo)
	if err != nil {
		t.Fatalf("mergeStereoIntoLibrosaJSON failed: %v", err)
	}

	var parsed map[string]interface{}
	if err := json.Unmarshal([]byte(merged), &parsed); err != nil {
		t.Fatalf("unmarshal merged: %v", err)
	}
	mixStereo := parsed["mix"].(map[string]interface{})["stereo"].(map[string]interface{})
	if mixStereo["lr_rms_balance_db"] != 0.25 {
		t.Fatalf("unexpected mix stereo balance: %v", mixStereo)
	}
	guitarStereo := parsed["demucs"].(map[string]interface{})["guitar"].(map[string]interface{})["stereo"].(map[string]interface{})
	if guitarStereo["lr_rms_balance_db"] != -3.1 {
		t.Fatalf("unexpected guitar stereo balance: %v", guitarStereo)
	}
}

func TestUpsertTrackDirectlyDLQPreservesHarmonics(t *testing.T) {
	d := &Dispatcher{}
	payload := IngestPayload{
		TrackHash: "harmonics-dlq-test-hash",
		Task: TaskPayload{
			FlacPath:         "C:/music/test.flac",
			TrackNumber:      1,
			AnalysisDecision: FullAnalysis,
		},
		LibrosaJSON:   json.RawMessage(`{"mix":{"scalars":{"bpm":115}}}`),
		EssentiaJSON:  json.RawMessage(`{"mood_happy":0.7}`),
		TensorJSON:    json.RawMessage(`{"mix":{"spectral_flux_mean":2.5}}`),
		HarmonicsJSON: json.RawMessage(`{"schema_version":"2.0","beat_count":482,"summary":{"harmonic_surprise_idyom":2.1}}`),
	}

	res := d.UpsertTrackDirectly(context.Background(), payload)
	if !res.Success || !res.SavedToDLQ {
		t.Fatalf("expected DLQ fallback success, got %+v", res)
	}

	dlqPath := filepath.Join(findProjectRoot(), "send_failed.db")
	db, err := sql.Open("sqlite", dlqPath)
	if err != nil {
		t.Fatalf("open dlq: %v", err)
	}
	defer db.Close()
	defer db.ExecContext(context.Background(), "DELETE FROM failed_payloads WHERE audio_hash = ?", payload.TrackHash)

	var harmonicsRaw string
	if err := db.QueryRowContext(context.Background(), "SELECT harmonics FROM failed_payloads WHERE audio_hash = ?", payload.TrackHash).Scan(&harmonicsRaw); err != nil {
		t.Fatalf("query harmonics from DLQ: %v", err)
	}
	var harm map[string]interface{}
	if err := json.Unmarshal([]byte(harmonicsRaw), &harm); err != nil {
		t.Fatalf("unmarshal harmonics: %v", err)
	}
	if harm["schema_version"] != "2.0" || harm["beat_count"].(float64) != 482 {
		t.Fatalf("unexpected harmonics in DLQ: %+v", harm)
	}
}
