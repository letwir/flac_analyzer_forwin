// Package dispatcher provides actors, worker pool coordination, and IO monad execution.
// Mor: TrackAudioHash -> (AnalysisSnapshot, Error)
package dispatcher

import (
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"time"
)

const hashSnapshotQuery = `
SELECT id, audio_hash, meta, features, predictions,
	COALESCE(harmonics::text, ''), analyzed_at, xmin::text::bigint
FROM raw.library_flac
WHERE audio_hash = $1
LIMIT 1`

// LookupAnalysisSnapshotByHash retrieves the PostgreSQL snapshot for an audio_hash
// so duplicate checks can distinguish complete v2.2 rows from legacy incomplete rows.
func (d *Dispatcher) LookupAnalysisSnapshotByHash(trackHash string) (AnalysisSnapshot, error) {
	if d.pgDB == nil || trackHash == "" {
		return AnalysisSnapshot{}, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	var snap AnalysisSnapshot
	var meta, features, predictions, harmonics string
	err := d.pgDB.QueryRowContext(ctx, hashSnapshotQuery, trackHash).Scan(
		&snap.RowID,
		&snap.AudioHash,
		&meta,
		&features,
		&predictions,
		&harmonics,
		&snap.AnalyzedAt,
		&snap.RowVersion,
	)
	if err == sql.ErrNoRows {
		return AnalysisSnapshot{}, nil
	}
	if err != nil {
		return AnalysisSnapshot{}, fmt.Errorf("postgres audio_hash lookup failed: %w", err)
	}
	snap.Exists = true
	snap.Meta = json.RawMessage(meta)
	snap.Features = json.RawMessage(features)
	snap.Predictions = json.RawMessage(predictions)
	if harmonics != "" {
		snap.Harmonics = json.RawMessage(harmonics)
	}
	return snap, nil
}

// CheckHashExistsInPostgres reports true only when audio_hash already has a complete
// current-schema (v2.2) analysis row in PostgreSQL. Legacy/incomplete rows return false
// so they are re-analyzed instead of silently skipped.
// SideEffectFn: CheckHashExistsInPostgres (IO Monad)
func (d *Dispatcher) CheckHashExistsInPostgres(trackHash string) (bool, error) {
	snap, err := d.LookupAnalysisSnapshotByHash(trackHash)
	if err != nil || !snap.Exists {
		return false, err
	}
	return DecideAnalysis(snap).Decision == Skip, nil
}
