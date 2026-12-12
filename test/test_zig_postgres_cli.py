"""Tests verifying zig/* Postgres CLI scripts align with the current raw.library_flac schema."""

from __future__ import annotations

import copy
import tomllib
import unittest
from pathlib import Path

from zig import check_tag_consistency, fix_empty_meta, migrate_features, repair_flac_tags

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_TOML = REPO_ROOT / "config.toml"
SCHEMA_SQL = REPO_ROOT / "sql" / "schema.sql"


SAMPLE_FEATURES = {
    "mix": {
        "scalars": {"bpm": 128.0, "zcr_mean": 0.08},
        "stereo": {
            "lr_rms_balance_db": -0.15,
            "lr_pan_index": -0.02,
            "lr_correlation": {"mean": 0.88},
        },
    },
    "demucs": {"vocals": {"scalars": {"rms_mean": 0.2}}},
}

SAMPLE_HARMONICS = {
    "schema_version": "2.0",
    "summary": {
        "harmonic_surprise_idyom": 2.41,
        "harmonic_entropy": 2.74,
        "harmonic_rhythm": 0.48,
        "modal_mixture_rate": 0.14,
        "tonal_tension_mean": 0.34,
    },
}


class TestZigPostgresCLIAlignment(unittest.TestCase):
    def test_migrate_features_select_query_uses_current_columns(self) -> None:
        q_all, params_all = migrate_features.build_migration_select_query(limit=5)
        self.assertIn("audio_hash", q_all)
        self.assertIn("filepath", q_all)
        self.assertIn("track_number", q_all)
        self.assertNotIn("track_hash", q_all)
        self.assertNotIn("file_path", q_all)
        self.assertEqual(params_all, (5,))

        q_one, params_one = migrate_features.build_migration_select_query(target_hash="abc123")
        self.assertIn("WHERE audio_hash = %s", q_one)
        self.assertEqual(params_one, ("abc123",))

    def test_migrate_features_merge_is_pure_and_preserves_stereo_and_demucs(self) -> None:
        original = copy.deepcopy(SAMPLE_FEATURES)
        merged = migrate_features.merge_jsonb_features_pure(
            original,
            {"scalars": {"voice_cpp": {"cpp_mean": 12.3}}, "sequences": {"voice_cpp_seq": [1.0, 2.0]}},
        )
        # Original must not be mutated
        self.assertNotIn("voice_cpp", original["mix"]["scalars"])
        self.assertEqual(merged["mix"]["scalars"]["voice_cpp"]["cpp_mean"], 12.3)
        self.assertEqual(merged["mix"]["stereo"], SAMPLE_FEATURES["mix"]["stereo"])
        self.assertEqual(merged["demucs"], SAMPLE_FEATURES["demucs"])

    def test_migrate_features_load_db_config_reads_database_url(self) -> None:
        cfg = migrate_features.load_db_config()
        if CONFIG_TOML.is_file():
            self.assertTrue(cfg.get("url"), "load_db_config should resolve [database].url from config.toml")

    def test_check_tag_consistency_includes_harmonics_stereo_and_track_number(self) -> None:
        rows = [
            (
                10,
                "M:/Music/album.flac",
                "hash1",
                {"title": "Track One"},
                SAMPLE_FEATURES,
                {"genre_dortmund_rock": 0.85},
                1,
                SAMPLE_HARMONICS,
                "Album Artist",
                "Album Name",
                "Artist Name",
                "Track One",
            ),
            (
                11,
                "M:/Music/album.flac",
                "hash2",
                {"title": "Track Two"},
                SAMPLE_FEATURES,
                {},
                4,
                SAMPLE_HARMONICS,
                "Album Artist",
                "Album Name",
                "Artist Name",
                "Track Two",
            ),
        ]
        tags = check_tag_consistency.build_expected_tags_for_rows(rows)
        self.assertEqual(tags.get("CUE_TRACK01_HARMONIC_SURPRISE"), "2.41")
        self.assertEqual(tags.get("CUE_TRACK04_HARMONIC_SURPRISE"), "2.41")
        self.assertIn("CUE_TRACK01_STEREO_CORRELATION", tags)
        self.assertIn("CUE_TRACK04_STEREO_LR_BALANCE_DB", tags)
        self.assertEqual(tags.get("CUE_TRACK01_LIBROSA_BPM"), "128")

        # Backwards compatibility with legacy 6-tuple
        legacy_tags = check_tag_consistency.build_expected_tags_for_rows([rows[0][:6]])
        self.assertEqual(legacy_tags.get("LIBROSA_BPM"), "128")
        self.assertIn("STEREO_CORRELATION", legacy_tags)

    def test_repair_flac_tags_includes_harmonics_stereo_and_track_number(self) -> None:
        rows = [
            (
                1,
                "M:/Music/single.flac",
                "hash_single",
                {"title": "Solo"},
                SAMPLE_FEATURES,
                {},
                None,
                SAMPLE_HARMONICS,
            )
        ]
        tags = repair_flac_tags.build_tags_for_file_group(rows)
        self.assertEqual(tags.get("HARMONIC_SURPRISE"), "2.41")
        self.assertEqual(tags.get("HARMONIC_ENTROPY"), "2.74")
        self.assertIn("STEREO_CORRELATION", tags)
        self.assertIn("STEREO_PAN_INDEX", tags)

        multi_rows = [
            (1, "M:/Music/cue.flac", "h1", {}, SAMPLE_FEATURES, {}, 2, SAMPLE_HARMONICS),
            (2, "M:/Music/cue.flac", "h2", {}, SAMPLE_FEATURES, {}, 5, SAMPLE_HARMONICS),
        ]
        multi_tags = repair_flac_tags.build_tags_for_file_group(multi_rows)
        self.assertEqual(multi_tags.get("CUE_TRACK02_HARMONIC_SURPRISE"), "2.41")
        self.assertEqual(multi_tags.get("CUE_TRACK05_HARMONIC_SURPRISE"), "2.41")

    def test_fix_empty_meta_extracts_flattened_columns(self) -> None:
        flat = fix_empty_meta.extract_flattened_columns(
            {
                "albumartist": ["VA"],
                "album": "Compilation",
                "artist": "Composer",
                "title": "  Track A  ",
            }
        )
        self.assertEqual(
            flat,
            {
                "album_artist": "VA",
                "album": "Compilation",
                "artist": "Composer",
                "title": "Track A",
            },
        )

    def test_schema_sql_includes_harmonics_and_history_trigger(self) -> None:
        ddl = SCHEMA_SQL.read_text(encoding="utf-8")
        self.assertIn("harmonics JSONB DEFAULT NULL", ddl)
        self.assertIn("idx_library_flac_harmonics_null", ddl)
        self.assertIn("OLD.harmonics IS DISTINCT FROM NEW.harmonics", ddl)

    def test_live_postgres_readonly_queries_succeed(self) -> None:
        if not CONFIG_TOML.is_file():
            self.skipTest("config.toml not present")
        try:
            import psycopg2
        except ImportError:
            self.skipTest("psycopg2 not installed")

        with CONFIG_TOML.open("rb") as f:
            cfg = tomllib.load(f)
        db_url = cfg.get("database", {}).get("url", "")
        if not db_url:
            self.skipTest("database.url not configured")

        try:
            conn = psycopg2.connect(
                db_url,
                connect_timeout=5,
                options="-c default_transaction_read_only=on -c statement_timeout=5000",
            )
        except Exception as exc:
            self.skipTest(f"PostgreSQL unreachable: {exc}")

        try:
            with conn.cursor() as cur:
                # 1. migrate_features.py query
                q_mig, p_mig = migrate_features.build_migration_select_query(limit=1)
                cur.execute(q_mig, p_mig)
                cur.fetchall()

                # 2. check_tag_consistency.py query
                cur.execute(
                    """
                    SELECT id, filepath, audio_hash, meta, features, predictions,
                           track_number, harmonics, album_artist, album, artist, title
                    FROM raw.library_flac
                    ORDER BY id ASC
                    LIMIT 1
                    """
                )
                consistency_rows = cur.fetchall()
                if consistency_rows:
                    check_tag_consistency.build_expected_tags_for_rows(consistency_rows)

                # 3. repair_flac_tags.py query (live harmonics row)
                cur.execute(
                    """
                    SELECT id, filepath, audio_hash, meta, features, predictions, track_number, harmonics
                    FROM raw.library_flac
                    WHERE harmonics IS NOT NULL
                    LIMIT 1
                    """
                )
                repair_rows = cur.fetchall()
                if repair_rows:
                    tags = repair_flac_tags.build_tags_for_file_group(repair_rows)
                    self.assertTrue(
                        any(k.endswith("HARMONIC_SURPRISE") for k in tags),
                        f"Expected HARMONIC_SURPRISE tag from live harmonics row, got keys sample: {list(tags)[:10]}",
                    )

                # 4. fix_empty_meta.py query (EXPLAIN validates column/type binding without full-table scan)
                cur.execute(
                    """
                    EXPLAIN
                    SELECT audio_hash, filepath, filename, track_number, album_artist, album, artist, title
                    FROM raw.library_flac
                    WHERE meta IS NULL OR meta = '{}'::jsonb OR meta = 'null'::jsonb
                    ORDER BY analyzed_at DESC NULLS LAST
                    LIMIT 1
                    """
                )
                cur.fetchall()
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
