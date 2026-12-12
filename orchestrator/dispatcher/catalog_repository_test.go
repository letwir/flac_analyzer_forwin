package dispatcher

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"testing"
	"time"
)

type stubCatalogStore struct {
	snapshotByHash map[string]AnalysisSnapshot
	repairTargets  map[int64]RepairTargetRow
	upsertOutcome  IngestWriteOutcome
	hasPrimary     bool
	dlqSaved       []DLQRecord
	dlqErr         error
}

func (s *stubCatalogStore) LookupSnapshotsByKeys(_ context.Context, _ []unregTrackKey, _ time.Duration) ([]analysisSnapshotRow, error) {
	return nil, nil
}

func (s *stubCatalogStore) LookupSnapshotByHash(_ context.Context, trackHash string) (AnalysisSnapshot, error) {
	return s.snapshotByHash[trackHash], nil
}

func (s *stubCatalogStore) LookupRepairTarget(_ context.Context, recordID int64) (RepairTargetRow, error) {
	t, ok := s.repairTargets[recordID]
	if !ok {
		return RepairTargetRow{}, fmt.Errorf("record %d not found", recordID)
	}
	return t, nil
}

func (s *stubCatalogStore) Close() error { return nil }

func (s *stubCatalogStore) HasPrimaryStore() bool { return s.hasPrimary }

func (s *stubCatalogStore) UpsertTrack(_ context.Context, _ IngestWriteRequest) IngestWriteOutcome {
	return s.upsertOutcome
}

func (s *stubCatalogStore) RepairEmptyJSONRecord(_ context.Context, _ RepairWriteRequest) IngestResult {
	return IngestResult{Success: true}
}

func (s *stubCatalogStore) SaveToDLQ(req DLQRecord) error {
	if s.dlqErr != nil {
		return s.dlqErr
	}
	s.dlqSaved = append(s.dlqSaved, req)
	return nil
}

func TestDispatcherCatalogAndIngestPortsDecoupledFromSQL(t *testing.T) {
	now := time.Now()
	completeSnap := AnalysisSnapshot{
		Exists:      true,
		RowID:       42,
		AudioHash:   "hash-complete",
		AnalyzedAt:  &now,
		Meta:        []byte(fmt.Sprintf(`{"analysis_schema_version":%d}`, AnalysisSchemaVersion)),
		Features:    []byte(`{"mix":{"bpm":120},"demucs":{"bass":{"a":1},"drums":{"a":1},"vocals":{"a":1},"other":{"a":1},"guitar":{"a":1},"piano":{"a":1}}}`),
		Predictions: []byte(`{"mood":0.5}`),
		Harmonics:   []byte(fmt.Sprintf(`{"schema_version":%q,"summary":{"k":1}}`, RequiredHarmonicsSchemaVersion)),
	}

	stub := &stubCatalogStore{
		snapshotByHash: map[string]AnalysisSnapshot{"hash-complete": completeSnap},
		repairTargets: map[int64]RepairTargetRow{
			99: {FilePath: `C:\music\broken.flac`, TrackNumber: 2, AudioHash: "hash-broken", IsEmpty: true},
		},
		hasPrimary:    true,
		upsertOutcome: IngestWriteOutcome{Err: errors.New("pg down")},
	}
	d := &Dispatcher{
		catalogRepo: stub,
		ingestStore: stub,
	}

	// 1. CatalogRepository hash lookup works without *sql.DB.
	dup, err := d.CheckHashExistsInPostgres("hash-complete")
	if err != nil || !dup {
		t.Fatalf("CheckHashExistsInPostgres = (%v, %v), want (true, nil)", dup, err)
	}

	// 2. CatalogRepository repair selection works without *sql.DB.
	selected, err := d.SelectEmptyJSONRepair(context.Background(), []TaskPayload{
		{FlacPath: `C:\music\broken.flac`, TrackNumber: 1},
		{FlacPath: `C:\music\broken.flac`, TrackNumber: 2},
	}, 99)
	if err != nil || len(selected) != 1 || selected[0].RepairRecordID != 99 || selected[0].RepairAudioHash != "hash-broken" {
		t.Fatalf("SelectEmptyJSONRepair unexpected: selected=%+v err=%v", selected, err)
	}

	// 3. IngestStore falls back cleanly to SaveToDLQ when primary store fails.
	res := d.UpsertTrackDirectly(context.Background(), IngestPayload{
		TrackHash:     "hash-new",
		Task:          TaskPayload{FlacPath: `C:\music\new.flac`, TrackNumber: 1, AnalysisDecision: FullAnalysis},
		LibrosaJSON:   json.RawMessage(`{"mix":{"bpm":120}}`),
		EssentiaJSON:  json.RawMessage(`{"mix":{"key":"C"}}`),
		TensorJSON:    json.RawMessage(`{"mix":{"mood":0.7}}`),
		HarmonicsJSON: json.RawMessage(`{"schema_version":"2.0","summary":{}}`),
	})
	if !res.Success || !res.SavedToDLQ {
		t.Fatalf("expected DLQ fallback success, got %+v", res)
	}
	if len(stub.dlqSaved) != 1 || stub.dlqSaved[0].TrackHash != "hash-new" {
		t.Fatalf("expected 1 DLQ record for hash-new, got %+v", stub.dlqSaved)
	}
}
