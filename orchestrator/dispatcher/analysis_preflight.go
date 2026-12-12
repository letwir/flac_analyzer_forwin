package dispatcher

import (
	"context"
	"database/sql"
	"fmt"
	"time"
)

const analysisPreflightQuery = `
WITH requested(filepath_key, track_number) AS (
	SELECT * FROM unnest($1::text[], $2::integer[])
)
SELECT library.id, library.filepath, COALESCE(library.track_number, 1),
	library.audio_hash, library.meta, library.features, library.predictions,
	COALESCE(library.harmonics::text, ''), library.analyzed_at, library.xmin::text::bigint
FROM raw.library_flac AS library
JOIN requested
	ON lower(replace(library.filepath, '/', E'\\')) = requested.filepath_key
	AND COALESCE(library.track_number, 1) = requested.track_number`

type analysisSnapshotRow struct {
	key      unregTrackKey
	snapshot AnalysisSnapshot
}

type analysisSnapshotLookup interface {
	Lookup(context.Context, []unregTrackKey) ([]analysisSnapshotRow, error)
}

type databaseAnalysisSnapshotLookup struct {
	pg      *sql.DB
	timeout time.Duration
}

func (l databaseAnalysisSnapshotLookup) Lookup(ctx context.Context, requested []unregTrackKey) ([]analysisSnapshotRow, error) {
	return NewPostgresCatalogStore(l.pg, "").LookupSnapshotsByKeys(ctx, requested, l.timeout)
}

func prepareAnalysisTasks(ctx context.Context, tasks []TaskPayload, lookup analysisSnapshotLookup) ([]TaskPayload, error) {
	keys := make([]unregTrackKey, len(tasks))
	normalized := make([]TaskPayload, len(tasks))
	for i, task := range tasks {
		key, err := newUnregTrackKey(task.FlacPath, task.TrackNumber)
		if err != nil {
			return nil, fmt.Errorf("normalize analysis key for track %d: %w", task.TrackNumber, err)
		}
		task.TrackNumber = key.trackNumber
		normalized[i], keys[i] = task, key
	}
	rows, err := lookup.Lookup(ctx, keys)
	if err != nil {
		return nil, fmt.Errorf("analysis preflight failed: %w", err)
	}
	byKey := make(map[unregTrackKey]AnalysisSnapshot, len(rows))
	for _, row := range rows {
		if _, duplicate := byKey[row.key]; duplicate {
			return nil, fmt.Errorf("analysis preflight returned duplicate row for track %d", row.key.trackNumber)
		}
		byKey[row.key] = row.snapshot
	}
	for i, key := range keys {
		snapshot := byKey[key]
		decision := DecideAnalysis(snapshot)
		if normalized[i].Force {
			decision = AnalysisDecisionResult{Decision: FullAnalysis, Reason: "forced", RowVersion: snapshot.RowVersion}
		}
		normalized[i].AnalysisDecision = decision.Decision
		normalized[i].AnalysisRowID = snapshot.RowID
		normalized[i].AnalysisRowVersion = snapshot.RowVersion
		normalized[i].AnalysisAudioHash = snapshot.AudioHash
	}
	return normalized, nil
}

func (d *Dispatcher) prepareAnalysisTasks(ctx context.Context, tasks []TaskPayload) ([]TaskPayload, error) {
	if d.prepareAnalysisFn != nil {
		return d.prepareAnalysisFn(ctx, tasks)
	}
	return prepareAnalysisTasks(ctx, tasks, repoAnalysisSnapshotLookup{repo: d.catalog(), timeout: unregDBTimeout(d.GetConfig())})
}
