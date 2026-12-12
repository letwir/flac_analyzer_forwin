package dispatcher

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
)

// SelectEmptyJSONRepair selects exactly one existing track. Healthy records
// produce an empty plan; missing/moved tracks fail rather than expanding scope.
func (d *Dispatcher) SelectEmptyJSONRepair(ctx context.Context, tasks []TaskPayload, recordID int64) ([]TaskPayload, error) {
	target, err := d.catalog().LookupRepairTarget(ctx, recordID)
	if err != nil {
		return nil, err
	}
	if !target.IsEmpty {
		return nil, nil
	}
	if target.AudioHash == "" {
		return nil, errors.New("repair record has no audio hash")
	}
	var selected []TaskPayload
	for _, task := range tasks {
		// Exact path is also required by the guarded UPDATE below.
		if task.FlacPath == target.FilePath && task.TrackNumber == target.TrackNumber {
			task.Force = true
			task.RepairRecordID, task.RepairAudioHash = recordID, target.AudioHash
			selected = append(selected, task)
		}
	}
	if len(selected) != 1 {
		return nil, fmt.Errorf("record %d does not match exactly one CUE track", recordID)
	}
	return selected, nil
}

const repairEmptyJSONQuery = `UPDATE raw.library_flac
SET meta = CASE WHEN meta = '{}' THEN $1 ELSE meta END,
    features = $2,
    predictions = CASE WHEN predictions = '{}' THEN $3 ELSE predictions END,
    analyzed_at = CURRENT_TIMESTAMP
WHERE id = $4 AND filepath = $5 AND track_number = $6
  AND audio_hash = $7 AND features = '{}'`

// Repairs never use an UPSERT or the generic DLQ replay: either could overwrite
// a now-healthy record or create a new row after the selected audio changed.
func (d *Dispatcher) updateEmptyJSONRecord(ctx context.Context, payload IngestPayload, meta, features, predictions json.RawMessage) IngestResult {
	return d.ingestRepo().RepairEmptyJSONRecord(ctx, RepairWriteRequest{
		TrackHash:       payload.TrackHash,
		Task:            payload.Task,
		MetaJSON:        meta,
		FeaturesJSON:    features,
		PredictionsJSON: predictions,
	})
}
