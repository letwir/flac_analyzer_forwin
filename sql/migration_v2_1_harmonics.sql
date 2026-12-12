-- ============================================================================
-- PostgreSQL Migration Script: v2.1 Harmonics (raw.library_flac.harmonics)
-- ============================================================================
-- 概要:
-- 1. raw.library_flac および raw.library_flac_history に harmonics JSONB (DEFAULT NULL) を追加
-- 2. 未解析レコード抽出用の部分インデックス (WHERE harmonics IS NULL) を追加
-- 3. 履歴自動退避トリガー (archive_library_flac_history) に harmonics 差分判定を追加
-- 4. 未解析レコード (WHERE harmonics IS NULL) の抽出用クエリ例を末尾に記載
-- ============================================================================

ALTER TABLE raw.library_flac
    ADD COLUMN IF NOT EXISTS harmonics JSONB DEFAULT NULL;

ALTER TABLE raw.library_flac_history
    ADD COLUMN IF NOT EXISTS harmonics JSONB DEFAULT NULL;

CREATE INDEX IF NOT EXISTS idx_library_flac_harmonics_null
    ON raw.library_flac (id)
    WHERE harmonics IS NULL;

CREATE OR REPLACE FUNCTION raw.archive_library_flac_history()
RETURNS TRIGGER AS $$
BEGIN
    IF (OLD.meta IS DISTINCT FROM NEW.meta)
       OR (OLD.features IS DISTINCT FROM NEW.features)
       OR (OLD.harmonics IS DISTINCT FROM NEW.harmonics) THEN
        INSERT INTO raw.library_flac_history (
            library_id, audio_hash, filepath, filename, track_number,
            album_artist, album, artist, title,
            meta, features, predictions, harmonics, collected_at, analyzed_at
        ) VALUES (
            OLD.id, OLD.audio_hash, OLD.filepath, OLD.filename, OLD.track_number,
            OLD.album_artist, OLD.album, OLD.artist, OLD.title,
            OLD.meta, OLD.features, OLD.predictions, OLD.harmonics, OLD.collected_at, OLD.analyzed_at
        );
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- v2.1 未解析レコード抽出クエリ例:
-- SELECT id, audio_hash, filepath FROM raw.library_flac WHERE harmonics IS NULL ORDER BY id;
