package dispatcher

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/lib/pq"
	_ "modernc.org/sqlite"
)

// RepairTargetRow holds the catalog metadata required to validate a single-record empty-JSON repair.
type RepairTargetRow struct {
	FilePath    string
	TrackNumber int
	AudioHash   string
	IsEmpty     bool
}

// IngestWriteRequest carries the prepared, schema-validated JSON payloads for PostgreSQL persistence.
type IngestWriteRequest struct {
	TrackHash       string
	Task            TaskPayload
	Filename        string
	MetaJSON        []byte
	FeaturesJSON    []byte
	PredictionsJSON []byte
	HarmonicsJSON   []byte
}

// IngestWriteOutcome captures the persistence result before DLQ fallback handling.
type IngestWriteOutcome struct {
	Applied  bool
	Conflict bool
	Reason   string
	Err      error
	Duration time.Duration
}

// RepairWriteRequest carries the validated payload for guarded empty-JSON record repair.
type RepairWriteRequest struct {
	TrackHash       string
	Task            TaskPayload
	MetaJSON        []byte
	FeaturesJSON    []byte
	PredictionsJSON []byte
}

// DLQRecord carries the serialized payloads preserved in send_failed.db when PostgreSQL is unavailable.
type DLQRecord struct {
	TrackHash   string
	Task        TaskPayload
	Filename    string
	Meta        []byte
	Features    []byte
	Predictions []byte
	Harmonics   []byte
}

// CatalogRepository abstracts read-side PostgreSQL catalog queries across preflight,
// hash deduplication, and repair selection.
type CatalogRepository interface {
	LookupSnapshotsByKeys(ctx context.Context, requested []unregTrackKey, timeout time.Duration) ([]analysisSnapshotRow, error)
	LookupSnapshotByHash(ctx context.Context, trackHash string) (AnalysisSnapshot, error)
	LookupRepairTarget(ctx context.Context, recordID int64) (RepairTargetRow, error)
	Close() error
}

// IngestStore abstracts write-side PostgreSQL UPSERT / guarded UPDATE / empty-JSON repair
// and SQLite DLQ fallback persistence.
type IngestStore interface {
	HasPrimaryStore() bool
	UpsertTrack(ctx context.Context, req IngestWriteRequest) IngestWriteOutcome
	RepairEmptyJSONRecord(ctx context.Context, req RepairWriteRequest) IngestResult
	SaveToDLQ(req DLQRecord) error
}

// PostgresCatalogStore is the cohesive production adapter implementing both CatalogRepository
// and IngestStore against PostgreSQL (`raw.library_flac`) and local SQLite DLQ (`send_failed.db`).
type PostgresCatalogStore struct {
	pg      *sql.DB
	dlqPath string
}

// NewPostgresCatalogStore constructs a catalog/ingest store adapter backed by pg and dlqPath.
func NewPostgresCatalogStore(pg *sql.DB, dlqPath string) *PostgresCatalogStore {
	return &PostgresCatalogStore{pg: pg, dlqPath: dlqPath}
}

func (s *PostgresCatalogStore) HasPrimaryStore() bool {
	return s != nil && s.pg != nil
}

func (s *PostgresCatalogStore) Close() error {
	if s == nil || s.pg == nil {
		return nil
	}
	return s.pg.Close()
}

func (s *PostgresCatalogStore) LookupSnapshotsByKeys(ctx context.Context, requested []unregTrackKey, timeout time.Duration) ([]analysisSnapshotRow, error) {
	if s == nil || s.pg == nil {
		return nil, errors.New("PostgreSQL analysis preflight is unavailable")
	}
	if len(requested) == 0 {
		return nil, nil
	}
	paths := make([]string, len(requested))
	tracks := make([]int, len(requested))
	for i, key := range requested {
		paths[i], tracks[i] = key.path, key.trackNumber
	}
	queryCtx := ctx
	var cancel context.CancelFunc
	if timeout > 0 {
		queryCtx, cancel = context.WithTimeout(ctx, timeout)
		defer cancel()
	}
	rows, err := s.pg.QueryContext(queryCtx, analysisPreflightQuery, pq.Array(paths), pq.Array(tracks))
	if err != nil {
		return nil, fmt.Errorf("query PostgreSQL analysis snapshots: %w", err)
	}
	defer rows.Close()

	result := make([]analysisSnapshotRow, 0, len(requested))
	for rows.Next() {
		var row analysisSnapshotRow
		var path, meta, features, predictions, harmonics string
		var track int
		if err := rows.Scan(&row.snapshot.RowID, &path, &track, &row.snapshot.AudioHash, &meta, &features, &predictions, &harmonics, &row.snapshot.AnalyzedAt, &row.snapshot.RowVersion); err != nil {
			return nil, fmt.Errorf("scan PostgreSQL analysis snapshot: %w", err)
		}
		row.key, err = newUnregTrackKey(path, track)
		if err != nil {
			return nil, fmt.Errorf("normalize PostgreSQL analysis snapshot: %w", err)
		}
		row.snapshot.Exists = true
		row.snapshot.Meta = json.RawMessage(meta)
		row.snapshot.Features = json.RawMessage(features)
		row.snapshot.Predictions = json.RawMessage(predictions)
		if harmonics != "" {
			row.snapshot.Harmonics = json.RawMessage(harmonics)
		}
		result = append(result, row)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("iterate PostgreSQL analysis snapshots: %w", err)
	}
	return result, nil
}

func (s *PostgresCatalogStore) LookupSnapshotByHash(ctx context.Context, trackHash string) (AnalysisSnapshot, error) {
	if s == nil || s.pg == nil || trackHash == "" {
		return AnalysisSnapshot{}, nil
	}
	queryCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()

	var snap AnalysisSnapshot
	var meta, features, predictions, harmonics string
	err := s.pg.QueryRowContext(queryCtx, hashSnapshotQuery, trackHash).Scan(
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

func (s *PostgresCatalogStore) LookupRepairTarget(ctx context.Context, recordID int64) (RepairTargetRow, error) {
	if s == nil || s.pg == nil || recordID <= 0 {
		return RepairTargetRow{}, errors.New("repair requires PostgreSQL and a positive record ID")
	}
	var target RepairTargetRow
	if err := s.pg.QueryRowContext(ctx,
		`SELECT filepath, track_number, audio_hash, features = '{}' FROM raw.library_flac WHERE id = $1`, recordID,
	).Scan(&target.FilePath, &target.TrackNumber, &target.AudioHash, &target.IsEmpty); err != nil {
		return RepairTargetRow{}, fmt.Errorf("read repair record %d: %w", recordID, err)
	}
	return target, nil
}

const (
	insertLibraryFlacQuery = `
			INSERT INTO raw.library_flac (
				audio_hash, filepath, filename, track_number, album_artist, album, artist, title, meta, features, predictions, harmonics, analyzed_at
			) VALUES (
				$1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, CURRENT_TIMESTAMP
			)
			ON CONFLICT (audio_hash) DO NOTHING;
		`

	guardedUpdateLibraryFlacQuery = `
				UPDATE raw.library_flac SET
					audio_hash=CASE WHEN $11='full' THEN $16 ELSE audio_hash END,
					filepath=$1, filename=$2, track_number=$3, album_artist=$4, album=$5, artist=$6, title=$7,
					meta=meta || $8::jsonb,
					features=CASE $11
						WHEN 'mix_only' THEN features || $9::jsonb
						WHEN 'stems_only' THEN jsonb_set(features, '{demucs}', COALESCE($9::jsonb->'demucs', '{}'::jsonb), true)
						ELSE $9::jsonb END,
					predictions=CASE WHEN $11='stems_only' THEN predictions ELSE $10::jsonb END,
					harmonics=COALESCE($15::jsonb, harmonics),
					analyzed_at=CURRENT_TIMESTAMP
				WHERE id=$12 AND xmin::text::bigint=$13 AND audio_hash=$14`
)

func (s *PostgresCatalogStore) UpsertTrack(ctx context.Context, req IngestWriteRequest) IngestWriteOutcome {
	if s == nil || s.pg == nil {
		return IngestWriteOutcome{}
	}
	var harmonicsParam interface{}
	if len(req.HarmonicsJSON) > 0 && string(req.HarmonicsJSON) != "null" {
		harmonicsParam = string(req.HarmonicsJSON)
	}
	task := req.Task
	started := time.Now()
	var (
		result  sql.Result
		execErr error
	)
	if task.AnalysisRowID > 0 {
		result, execErr = s.pg.ExecContext(ctx, guardedUpdateLibraryFlacQuery,
			task.FlacPath, req.Filename, task.TrackNumber, task.AlbumArtist, task.Album, task.Artist, task.Title,
			string(req.MetaJSON), string(req.FeaturesJSON), string(req.PredictionsJSON), string(task.AnalysisDecision),
			task.AnalysisRowID, task.AnalysisRowVersion, task.AnalysisAudioHash, harmonicsParam, req.TrackHash,
		)
	} else {
		result, execErr = s.pg.ExecContext(ctx, insertLibraryFlacQuery,
			req.TrackHash, task.FlacPath, req.Filename, task.TrackNumber,
			task.AlbumArtist, task.Album, task.Artist, task.Title,
			string(req.MetaJSON), string(req.FeaturesJSON), string(req.PredictionsJSON), harmonicsParam,
		)
	}
	if execErr != nil {
		return IngestWriteOutcome{Err: execErr}
	}
	rows, rowsErr := result.RowsAffected()
	if rowsErr != nil {
		return IngestWriteOutcome{Err: rowsErr}
	}
	if rows != 1 {
		reason := "analysis row appeared after preflight"
		if task.AnalysisRowID > 0 {
			reason = "analysis row changed after preflight"
		}
		return IngestWriteOutcome{Conflict: true, Reason: reason}
	}
	return IngestWriteOutcome{Applied: true, Duration: time.Since(started)}
}

func (s *PostgresCatalogStore) RepairEmptyJSONRecord(ctx context.Context, req RepairWriteRequest) IngestResult {
	task := req.Task
	if s == nil || s.pg == nil || task.RepairAudioHash == "" || req.TrackHash != task.RepairAudioHash {
		return IngestResult{ErrorMessage: "repair requires the original audio hash and PostgreSQL connection"}
	}
	result, err := s.pg.ExecContext(ctx, repairEmptyJSONQuery,
		string(req.MetaJSON), string(req.FeaturesJSON), string(req.PredictionsJSON), task.RepairRecordID,
		task.FlacPath, task.TrackNumber, task.RepairAudioHash)
	if err != nil {
		return IngestResult{ErrorMessage: fmt.Sprintf("guarded repair failed: %v", err)}
	}
	count, err := result.RowsAffected()
	if err != nil || count != 1 {
		return IngestResult{ErrorMessage: "repair guard rejected update: record changed, disappeared, or is no longer empty"}
	}
	return IngestResult{Success: true}
}

func (s *PostgresCatalogStore) SaveToDLQ(req DLQRecord) error {
	dlqPath := s.dlqPath
	if dlqPath == "" {
		return errors.New("DLQ database path is empty")
	}
	dlqDB, err := sql.Open("sqlite", dlqPath+"?_journal_mode=WAL&_busy_timeout=5000")
	if err != nil {
		return fmt.Errorf("failed to open DLQ sqlite: %w", err)
	}
	defer dlqDB.Close()

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	schema := `
		CREATE TABLE IF NOT EXISTS failed_payloads (
			audio_hash TEXT PRIMARY KEY,
			filepath TEXT,
			filename TEXT,
			track_number INTEGER,
			album_artist TEXT,
			album TEXT,
			artist TEXT,
			title TEXT,
			meta JSON,
			features JSON,
			predictions JSON,
			harmonics JSON,
			failed_at DATETIME DEFAULT CURRENT_TIMESTAMP
		);
	`
	if _, err := dlqDB.ExecContext(ctx, schema); err != nil {
		return fmt.Errorf("failed to create DLQ schema: %w", err)
	}
	// 既存 DLQ DB に対する後方互換マイグレーション（列が既にあれば無視）
	_, _ = dlqDB.ExecContext(ctx, `ALTER TABLE failed_payloads ADD COLUMN harmonics JSON;`)

	var harmonicsVal interface{}
	if len(req.Harmonics) > 0 && string(req.Harmonics) != "null" {
		harmonicsVal = string(req.Harmonics)
	}

	insertSQL := `
		INSERT OR REPLACE INTO failed_payloads (
			audio_hash, filepath, filename, track_number, album_artist, album, artist, title, meta, features, predictions, harmonics
		) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
	`
	_, err = dlqDB.ExecContext(
		ctx,
		insertSQL,
		req.TrackHash,
		req.Task.FlacPath,
		req.Filename,
		req.Task.TrackNumber,
		req.Task.AlbumArtist,
		req.Task.Album,
		req.Task.Artist,
		req.Task.Title,
		string(req.Meta),
		string(req.Features),
		string(req.Predictions),
		harmonicsVal,
	)
	if err != nil {
		return fmt.Errorf("failed to insert payload into DLQ: %w", err)
	}
	return nil
}

// repoAnalysisSnapshotLookup adapts any CatalogRepository to the analysisSnapshotLookup interface.
type repoAnalysisSnapshotLookup struct {
	repo    CatalogRepository
	timeout time.Duration
}

func (l repoAnalysisSnapshotLookup) Lookup(ctx context.Context, requested []unregTrackKey) ([]analysisSnapshotRow, error) {
	if l.repo == nil {
		return nil, errors.New("PostgreSQL analysis preflight is unavailable")
	}
	return l.repo.LookupSnapshotsByKeys(ctx, requested, l.timeout)
}
