package dispatcher

import (
	"context"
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
	return d.catalog().LookupSnapshotByHash(context.Background(), trackHash)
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
