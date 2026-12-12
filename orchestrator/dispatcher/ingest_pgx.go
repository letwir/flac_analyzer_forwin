// Package dispatcher provides the task dispatching and IO monad operations for flac_analyzer.
// Mor(TaskPayload * FeaturePayload -> IngestResult)
// Functor(f o g) | Semantics(Category: IO Monad Ingestion Effect)
package dispatcher

import (
	"context"
	"encoding/json"
	"fmt"
	"path/filepath"
	"time"

	"flac_analyzer/orchestrator/metrics"
	"flac_analyzer/orchestrator/state"
)

// IngestPayload は各ワーカーから収集された特徴量・推論結果のインメモリ統合データですわ！
type IngestPayload struct {
	TrackHash     string          `json:"track_hash"`
	Task          TaskPayload     `json:"task"`
	LibrosaJSON   json.RawMessage `json:"librosa_json"`
	EssentiaJSON  json.RawMessage `json:"essentia_json"`
	TensorJSON    json.RawMessage `json:"tensor_json"`
	HarmonicsJSON json.RawMessage `json:"harmonics_json,omitempty"`
}

// IngestResult は PostgreSQL への UPSERT 結果を保持するモナド構造体ですの。
type IngestResult struct {
	Success      bool          `json:"success"`
	SavedToDLQ   bool          `json:"saved_to_dlq"`
	Conflict     bool          `json:"conflict"`
	DBDuration   time.Duration `json:"db_duration"`
	ErrorMessage string        `json:"error_message,omitempty"`
}

func validateAnalysisWrite(task TaskPayload, trackHash string) error {
	if task.AnalysisDecision == "" {
		return fmt.Errorf("missing analysis preflight decision")
	}
	if trackHash == "" {
		return fmt.Errorf("missing computed track hash")
	}
	// Partial merges (MixOnly / StemsOnly) must never mix features across different
	// audio hashes. FullAnalysis replaces all analysis outputs atomically under xmin
	// guard, so it may safely upgrade legacy v1 rows whose stored audio_hash differs.
	if task.AnalysisRowID > 0 && task.AnalysisDecision != FullAnalysis && trackHash != task.AnalysisAudioHash {
		return fmt.Errorf("analysis source hash changed after preflight")
	}
	return nil
}

// MergeFeaturesAndPredictions は Librosa, Tensor, Essentia の各生JSONを PostgreSQL の features / predictions 構造へ統合する純粋射ですわ！
func MergeFeaturesAndPredictions(librosaRaw, essentiaRaw, tensorRaw json.RawMessage) (json.RawMessage, json.RawMessage, json.RawMessage, error) {
	var err error
	librosaRaw, err = wrapWorkerJSON(librosaRaw, "features", true)
	if err != nil {
		return nil, nil, nil, fmt.Errorf("librosa: %w", err)
	}
	tensorRaw, err = wrapWorkerJSON(tensorRaw, "features", true)
	if err != nil {
		return nil, nil, nil, fmt.Errorf("tensor: %w", err)
	}
	essentiaRaw, err = wrapWorkerJSON(essentiaRaw, "predictions", false)
	if err != nil {
		return nil, nil, nil, fmt.Errorf("essentia: %w", err)
	}
	// 1. Librosa features & meta のパース
	var libData struct {
		Meta     map[string]interface{} `json:"meta"`
		Features map[string]interface{} `json:"features"`
	}
	if len(librosaRaw) > 0 {
		if err := json.Unmarshal(librosaRaw, &libData); err != nil {
			return nil, nil, nil, fmt.Errorf("failed to unmarshal librosa JSON: %w", err)
		}
	}
	if libData.Features == nil {
		libData.Features = make(map[string]interface{})
	}
	if libData.Meta == nil {
		libData.Meta = make(map[string]interface{})
	}

	// 2. Tensor features のマージ (mix および demucs サブステムへ注入)
	if len(tensorRaw) > 0 {
		mergeTensorFeaturesPure(libData.Features, tensorRaw)
	}

	// 3. Essentia predictions のパース
	var essData struct {
		Predictions map[string]interface{} `json:"predictions"`
	}
	if len(essentiaRaw) > 0 {
		if err := json.Unmarshal(essentiaRaw, &essData); err != nil {
			return nil, nil, nil, fmt.Errorf("failed to unmarshal essentia JSON: %w", err)
		}
	}
	if essData.Predictions == nil {
		essData.Predictions = make(map[string]interface{})
	}

	mergedFeatures, err := json.Marshal(libData.Features)
	if err != nil {
		return nil, nil, nil, fmt.Errorf("failed to marshal merged features: %w", err)
	}

	mergedPredictions, err := json.Marshal(essData.Predictions)
	if err != nil {
		return nil, nil, nil, fmt.Errorf("failed to marshal merged predictions: %w", err)
	}

	metaJSON, err := json.Marshal(libData.Meta)
	if err != nil {
		return nil, nil, nil, fmt.Errorf("failed to marshal meta: %w", err)
	}

	return metaJSON, mergedFeatures, mergedPredictions, nil
}

// wrapWorkerJSON owns the persistence envelope. Daemons return bare maps;
// older queued payloads already contain the envelope and remain supported.
func wrapWorkerJSON(raw json.RawMessage, key string, stems bool) (json.RawMessage, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil {
		return nil, err
	}
	if data == nil {
		return nil, fmt.Errorf("expected JSON object, got null")
	}
	wrapped, enveloped := data[key]
	if enveloped {
		contents, ok := wrapped.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("%s must be an object", key)
		}
		data = contents
	}
	if stems {
		for name, value := range data {
			if name != "mix" && name != "demucs" {
				return nil, fmt.Errorf("unexpected feature field %q", name)
			}
			if _, ok := value.(map[string]any); !ok {
				return nil, fmt.Errorf("stem %q must be an object", name)
			}
			if name == "demucs" {
				for stem, features := range value.(map[string]any) {
					if _, ok := features.(map[string]any); !ok {
						return nil, fmt.Errorf("demucs stem %q must be an object", stem)
					}
				}
			}
		}
	}
	if enveloped {
		return raw, nil
	}
	return json.Marshal(map[string]any{key: data})
}

// prepareIngestJSON supplements worker metadata with the task's track identity.
// Existing metadata wins; missing fields use the same task used by SQL columns.
func prepareIngestJSON(payload IngestPayload) (json.RawMessage, json.RawMessage, json.RawMessage, error) {
	metaJSON, features, predictions, err := MergeFeaturesAndPredictions(payload.LibrosaJSON, payload.EssentiaJSON, payload.TensorJSON)
	if err != nil {
		return nil, nil, nil, err
	}
	var featureMap map[string]map[string]any
	if err := json.Unmarshal(features, &featureMap); err != nil {
		return nil, nil, nil, err
	}
	hasFeatures := len(featureMap["mix"]) > 0
	for _, stem := range featureMap["demucs"] {
		if values, ok := stem.(map[string]any); ok && len(values) > 0 {
			hasFeatures = true
		}
	}
	if !hasFeatures {
		return nil, nil, nil, fmt.Errorf("refusing to ingest empty features")
	}
	var meta map[string]any
	if err := json.Unmarshal(metaJSON, &meta); err != nil {
		return nil, nil, nil, err
	}
	for key, value := range map[string]any{
		"title": payload.Task.Title, "artist": payload.Task.Artist,
		"album": payload.Task.Album, "album_artist": payload.Task.AlbumArtist,
		"track_number": payload.Task.TrackNumber,
	} {
		if _, exists := meta[key]; !exists {
			meta[key] = value
		}
	}
	// Always stamp current schema version so meta || $8::jsonb upgrades legacy rows.
	meta["analysis_schema_version"] = AnalysisSchemaVersion
	metaJSON, err = json.Marshal(meta)
	return metaJSON, features, predictions, err
}

// mergeTensorFeaturesPure は Tensor 特徴量 JSON を Librosa features マップへマージする純粋補助射ですわ！
func mergeTensorFeaturesPure(libFeatures map[string]interface{}, tensorRaw json.RawMessage) {
	var tensorData struct {
		Features map[string]interface{} `json:"features"`
	}
	if err := json.Unmarshal(tensorRaw, &tensorData); err != nil || tensorData.Features == nil {
		return
	}

	for stemName, stemFeats := range tensorData.Features {
		featsMap, isMap := stemFeats.(map[string]interface{})
		if !isMap {
			continue
		}

		if stemName == "mix" {
			mixMap, ok := libFeatures["mix"].(map[string]interface{})
			if !ok {
				mixMap = make(map[string]interface{})
				libFeatures["mix"] = mixMap
			}
			for k, v := range featsMap {
				mixMap[k] = v
			}
			continue
		}

		if stemName == "demucs" {
			demucsMap, ok := libFeatures["demucs"].(map[string]interface{})
			if !ok {
				demucsMap = make(map[string]interface{})
				libFeatures["demucs"] = demucsMap
			}
			for subStem, subFeats := range featsMap {
				subVals, isSubMap := subFeats.(map[string]interface{})
				if !isSubMap {
					continue
				}
				targetSub, subOk := demucsMap[subStem].(map[string]interface{})
				if !subOk {
					targetSub = make(map[string]interface{})
					demucsMap[subStem] = targetSub
				}
				for k, v := range subVals {
					targetSub[k] = v
				}
			}
		}
	}
}

// ingestWorker はメインの解析ワーカーから非同期にペイロードを受け取り、
// タイムアウト付きで PostgreSQL または SQLite DLQ へ永続化する独立バックグラウンド射ですわ！
func (d *Dispatcher) ingestWorker() {
	defer d.ingestWg.Done()

	for payload := range d.ingestQueue {
		d.processIngestPayloadComplex(payload)
	}
}

// processIngestPayloadComplex は1件の IngestPayload に対して Panic Recovery を施し、
// タイムアウト付きの DB UPSERT / DLQ 退避・状態更新・メトリクス計測を完遂する堅牢な IO 射ですわ！
func (d *Dispatcher) processIngestPayloadComplex(payload IngestPayload) {
	// Advisory 3: 予期せぬ panic を安全にキャッチして IngestWorker の脱落を完全防止
	defer func() {
		if r := recover(); r != nil {
			d.LogError("[IngestWorker] Panic recovered during ingestion for %s (Track %d): %v", payload.Task.FlacPath, payload.Task.TrackNumber, r)
			if payload.Task.RepairRecordID == 0 {
				_ = d.saveToSQLiteDLQ(payload.TrackHash, payload.Task, filepath.Base(payload.Task.FlacPath), payload.LibrosaJSON, payload.TensorJSON, payload.EssentiaJSON, payload.HarmonicsJSON)
			}
			d.db.UpdateStatus(payload.Task.FlacPath, payload.Task.TrackNumber, state.StatusFailed, fmt.Sprintf("Panic in IngestWorker: %v", r))
			d.telemetry().RecordTaskOutcome(metrics.TaskOutcomeError)
		}
	}()

	currentCfg := d.GetConfig()
	timeoutSec := currentCfg.DBTimeoutSec
	if timeoutSec <= 0 {
		timeoutSec = 20
	}
	dbTimeout := time.Duration(timeoutSec) * time.Second

	// Advisory 4: context.WithTimeout に対する RAII defer cancel() の徹底
	baseCtx := d.currentExecutionContext()
	if baseCtx == context.Background() {
		baseCtx = d.ingestCtx
	}
	ctx, cancel := context.WithTimeout(baseCtx, dbTimeout)
	defer cancel()

	ingestStart := time.Now()
	ingestRes := d.UpsertTrackDirectly(ctx, payload)

	if d.statsTracker != nil {
		d.statsTracker.RecordStageDuration("db_ingest", time.Since(ingestStart))
	}

	task := payload.Task
	if !ingestRes.Success {
		if ingestRes.Conflict {
			d.LogWarn("[IngestWorker] PostgreSQL write conflict (%s); retrying %s (Track %d)", ingestRes.ErrorMessage, task.FlacPath, task.TrackNumber)
			d.db.UpdateStatus(task.FlacPath, task.TrackNumber, state.StatusFailedMaybeRetry, ingestRes.ErrorMessage)
			d.telemetry().RecordTaskOutcome(metrics.TaskOutcomeRetryPending)
			return
		}
		d.LogError("[IngestWorker] DB and DLQ both failed for %s (Track %d): %s", task.FlacPath, task.TrackNumber, ingestRes.ErrorMessage)
		d.db.UpdateStatus(task.FlacPath, task.TrackNumber, state.StatusFailed, fmt.Sprintf("Ingestion failed: %s", ingestRes.ErrorMessage))
		d.telemetry().RecordTaskOutcome(metrics.TaskOutcomeError)
		return
	}

	if ingestRes.SavedToDLQ {
		d.LogWarn("[IngestWorker] DLQ fallback triggered for %s (Track %d). Preserved in send_failed.db.", task.FlacPath, task.TrackNumber)
		d.db.UpdateStatus(task.FlacPath, task.TrackNumber, state.StatusFailedMaybeRetry, "Saved to DLQ (send_failed.db)")
		d.telemetry().RecordTaskOutcome(metrics.TaskOutcomeRetryPending)
		return
	}

	d.LogInfo("[IngestWorker] Successfully ingested into PostgreSQL: %q", taskQueueLabel(task))
	d.db.UpdateStatus(task.FlacPath, task.TrackNumber, state.StatusCompleted, "")
	d.telemetry().RecordTaskOutcome(metrics.TaskOutcomeSuccess)
}

// UpsertTrackDirectly は Go オーケストレーターから直接 PostgreSQL (raw.library_flac) へ UPSERT を敢行し、
// 接続障害・タイムアウト時は SQLite DLQ (send_failed.db) へ完全フォールバックする IO エフェクト射ですわ！
func (d *Dispatcher) UpsertTrackDirectly(ctx context.Context, payload IngestPayload) IngestResult {
	metaJSON, featuresJSON, predictionsJSON, err := prepareIngestJSON(payload)
	if err != nil {
		return IngestResult{
			Success:      false,
			ErrorMessage: fmt.Sprintf("Feature merge error: %v", err),
		}
	}

	filename := filepath.Base(payload.Task.FlacPath)
	task := payload.Task
	if task.RepairRecordID > 0 {
		return d.updateEmptyJSONRecord(ctx, payload, metaJSON, featuresJSON, predictionsJSON)
	}
	if err := validateAnalysisWrite(task, payload.TrackHash); err != nil {
		return IngestResult{Conflict: task.AnalysisRowID > 0, ErrorMessage: fmt.Sprintf("ingest refused: %v", err)}
	}

	store := d.ingestRepo()

	// 1. PostgreSQL への直接 UPSERT / guarded UPDATE を試行 (タイムアウト付き context で厳格保護)
	if store.HasPrimaryStore() {
		outcome := store.UpsertTrack(ctx, IngestWriteRequest{
			TrackHash:       payload.TrackHash,
			Task:            task,
			Filename:        filename,
			MetaJSON:        metaJSON,
			FeaturesJSON:    featuresJSON,
			PredictionsJSON: predictionsJSON,
			HarmonicsJSON:   payload.HarmonicsJSON,
		})
		if outcome.Conflict {
			return IngestResult{Conflict: true, ErrorMessage: outcome.Reason}
		}
		if outcome.Applied {
			if task.AnalysisRowID == 0 {
				d.LogInfo("[DirectIngest] PostgreSQL direct UPSERT succeeded (Hash: %s, Time: %v)", payload.TrackHash, outcome.Duration)
			}
			return IngestResult{Success: true, DBDuration: outcome.Duration}
		}
		if outcome.Err != nil {
			if task.AnalysisRowID > 0 {
				d.LogWarn("[DirectIngest] PostgreSQL guarded UPDATE error/timeout (%v): %v", ctx.Err(), outcome.Err)
			} else {
				d.LogWarn("[DirectIngest] PostgreSQL UPSERT error/timeout (%v): %v. Falling back to local DLQ (send_failed.db)...", ctx.Err(), outcome.Err)
			}
		}
	}

	// 2. PostgreSQL 未接続または書き込み失敗時のローカル SQLite DLQ フォールバック (Safety Guard)
	dlqErr := d.saveToSQLiteDLQ(payload.TrackHash, task, filename, metaJSON, featuresJSON, predictionsJSON, payload.HarmonicsJSON)
	if dlqErr != nil {
		d.LogError("[DirectIngest] Critical: DLQ fallback also failed for %s: %v", payload.TrackHash, dlqErr)
		return IngestResult{
			Success:      false,
			ErrorMessage: fmt.Sprintf("PostgreSQL and DLQ both failed: %v", dlqErr),
		}
	}

	d.LogWarn("[DirectIngest] Safely preserved payload in DLQ (send_failed.db) for Hash: %s", payload.TrackHash)
	return IngestResult{
		Success:    true,
		SavedToDLQ: true,
	}
}

// saveToSQLiteDLQ は PostgreSQL 接続不能時にローカル SQLite へ解析結果を退避する不変保護射ですわ。
func (d *Dispatcher) saveToSQLiteDLQ(trackHash string, task TaskPayload, filename string, meta, features, predictions, harmonics []byte) error {
	return d.ingestRepo().SaveToDLQ(DLQRecord{
		TrackHash:   trackHash,
		Task:        task,
		Filename:    filename,
		Meta:        meta,
		Features:    features,
		Predictions: predictions,
		Harmonics:   harmonics,
	})
}
