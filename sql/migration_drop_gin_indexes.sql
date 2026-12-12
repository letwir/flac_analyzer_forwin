-- ============================================================================
-- PostgreSQL Migration Script: Drop JSONB GIN Indexes & Add Harmonics Partial Index
-- ============================================================================
-- 実行上の注意:
-- - CONCURRENTLY 句を含む DDL はトランザクションブロック内で実行できません。
-- - BEGIN / COMMIT で囲まず、また psql の -1 (--single-transaction) オプションを
--   付けずに実行してください。
--   例: psql -h <host> -U <user> -d <dbname> -f sql/migration_drop_gin_indexes.sql
-- ============================================================================

DROP INDEX CONCURRENTLY IF EXISTS raw.idx_library_flac_features_gin;
DROP INDEX CONCURRENTLY IF EXISTS raw.idx_library_flac_harmonics_gin;
DROP INDEX CONCURRENTLY IF EXISTS raw.idx_library_flac_predictions_gin;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_library_flac_harmonics_null
    ON raw.library_flac (id)
    WHERE harmonics IS NULL;

-- ----------------------------------------------------------------------------
-- 実行後の検証クエリ例 (コメントアウト):
-- ----------------------------------------------------------------------------
-- SELECT indexname, indexdef
-- FROM pg_indexes
-- WHERE schemaname = 'raw' AND tablename = 'library_flac'
-- ORDER BY indexname;
--
-- SELECT
--     pg_size_pretty(pg_relation_size('raw.library_flac')) AS table_size,
--     pg_size_pretty(pg_indexes_size('raw.library_flac')) AS indexes_size,
--     pg_size_pretty(pg_total_relation_size('raw.library_flac')) AS total_size;
