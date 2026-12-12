"""
test_harmonics_h5.py
====================
H5 (統合パイプライン -> harmonics JSONB スキーマ -> FLAC タグ生成 -> マイグレーション SQL) の E2E テスト。
"""

import os
import re
import numpy as np

from analyzer.harmonics_chords import CHORD_INDEX, CHORD_TEMPLATES
from analyzer.harmonics_pipeline import analyze_harmonics_payload
from flac_tagger import build_flac_tags, build_harmonics_tags


def test_e2e_harmonics_pipeline_and_tagger():
    # 32拍 (各拍10フレーム = 320フレーム) の合成データ
    seq = ["C", "G", "Am", "F"] * 8
    beat_chroma = np.stack([CHORD_TEMPLATES[CHORD_INDEX[c]] for c in seq], axis=1)
    frame_chroma = np.repeat(beat_chroma, 10, axis=1)
    beat_frames = np.arange(0, 320, 10)

    mix_rms = np.full(320, 0.7)
    vocal_rms = np.full(320, 0.8)
    vocal_rms[120:200] = 0.01  # 12..20拍を間奏
    other_rms = np.full(320, 0.4)
    other_rms[120:200] = 1.0   # ソロで突出

    vocal_f0 = np.repeat([261.63, 293.66, 329.63, 349.23, 392.00, 349.23, 329.63, 293.66], 40)
    bass_f0 = np.repeat([130.81, 110.00, 98.00, 87.31, 98.00, 110.00, 123.47, 130.81], 40)

    payload = analyze_harmonics_payload(
        chroma_cqt=frame_chroma,
        beat_frames=beat_frames,
        sr=22050,
        hop_length=512,
        duration_sec=16.0,
        source="other+bass",
        mix_rms=mix_rms,
        vocal_rms=vocal_rms,
        stem_rms_map={"other": other_rms},
        vocal_f0_hz=vocal_f0,
        bass_f0_hz=bass_f0,
    )

    assert payload["schema_version"] == "2.0"
    assert payload["source"] == "other+bass"
    assert payload["beat_count"] == 32
    assert len(payload["beat_chords"]) == 32
    assert "passing_chords" in payload
    assert len(payload["sections"]) >= 1
    assert "chord_progression_preview" in payload["sections"][0]
    assert len(payload["solos"]) == 1
    assert payload["solos"][0]["lead_stem"] == "other"

    # タグ生成テスト
    tags = build_flac_tags(
        librosa_data={"features": {}, "harmonics": payload},
        essentia_data={"predictions": {}},
        tensor_data={"features": {}},
    )
    expected_tags = [
        "HARMONIC_SURPRISE",
        "HARMONIC_SURPRISE_STD",
        "HARMONIC_ENTROPY",
        "HARMONIC_RHYTHM",
        "MODAL_MIXTURE_RATE",
        "MODULATION_DENSITY",
        "LOOP_COVERAGE",
        "TONAL_TENSION",
        "MELODIC_IC",
        "VOICE_LEADING",
    ]
    for t in expected_tags:
        assert t in tags, f"Missing tag: {t}"

    # 冪等性チェック
    tags2 = build_harmonics_tags(payload)
    for t in expected_tags:
        assert tags[t] == tags2[t]


def test_migration_sql_exists_and_contains_harmonics():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sql_path = os.path.join(repo_root, "sql", "migration_v2_1_harmonics.sql")
    assert os.path.exists(sql_path)
    with open(sql_path, "r", encoding="utf-8") as f:
        sql = f.read()
    assert "ADD COLUMN IF NOT EXISTS harmonics JSONB DEFAULT NULL" in sql
    assert "raw.library_flac_history" in sql
    assert "OLD.harmonics IS DISTINCT FROM NEW.harmonics" in sql
    assert re.search(r"USING\s+gin", sql, re.IGNORECASE) is None
    assert "CREATE INDEX IF NOT EXISTS idx_library_flac_harmonics_null" in sql
    assert "WHERE harmonics IS NULL" in sql


def test_schema_sql_has_no_gin_indexes():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    schema_path = os.path.join(repo_root, "sql", "schema.sql")
    assert os.path.exists(schema_path)
    with open(schema_path, "r", encoding="utf-8") as f:
        sql = f.read()
    assert re.search(r"USING\s+gin", sql, re.IGNORECASE) is None


def test_migration_drop_gin_indexes_sql_contract():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    drop_sql_path = os.path.join(repo_root, "sql", "migration_drop_gin_indexes.sql")
    assert os.path.exists(drop_sql_path)
    with open(drop_sql_path, "r", encoding="utf-8") as f:
        sql = f.read()

    # Strip SQL line comments before checking for transaction statements
    non_comment_sql = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("--")
    )
    assert re.search(r"\bBEGIN\b", non_comment_sql, re.IGNORECASE) is None
    assert re.search(r"\bCOMMIT\b", non_comment_sql, re.IGNORECASE) is None

    for idx_name in (
        "raw.idx_library_flac_features_gin",
        "raw.idx_library_flac_harmonics_gin",
        "raw.idx_library_flac_predictions_gin",
    ):
        assert f"DROP INDEX CONCURRENTLY IF EXISTS {idx_name}" in non_comment_sql

    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_library_flac_harmonics_null" in non_comment_sql
    assert "ON raw.library_flac (id)" in non_comment_sql
    assert "WHERE harmonics IS NULL" in non_comment_sql
