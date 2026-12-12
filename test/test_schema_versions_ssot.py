"""Tests verifying schema_versions.toml is the single source of truth across Python and Go."""

from __future__ import annotations

import tempfile
import tomllib
import unittest
from pathlib import Path

import constants
from analyzer import harmonics_pipeline

REPO_ROOT = Path(__file__).resolve().parent.parent
SSOT_PATH = REPO_ROOT / "schema_versions.toml"


class TestSchemaVersionsSSOT(unittest.TestCase):
    def test_python_modules_match_schema_versions_toml(self) -> None:
        self.assertTrue(SSOT_PATH.is_file(), f"Missing {SSOT_PATH}")
        with SSOT_PATH.open("rb") as f:
            raw = tomllib.load(f)

        self.assertEqual(constants.ANALYSIS_SCHEMA_VERSION, raw["analysis_schema_version"])
        self.assertEqual(constants.HARMONICS_SCHEMA_VERSION, raw["harmonics_schema_version"])
        self.assertEqual(harmonics_pipeline.HARMONICS_SCHEMA_VERSION, raw["harmonics_schema_version"])

    def test_loader_rejects_invalid_schema_versions_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_zero = Path(tmp) / "zero.toml"
            p_zero.write_text('analysis_schema_version = 0\nharmonics_schema_version = "2.0"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                constants.load_schema_versions(p_zero)

            p_empty = Path(tmp) / "empty.toml"
            p_empty.write_text('analysis_schema_version = 2\nharmonics_schema_version = ""\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                constants.load_schema_versions(p_empty)

    def test_no_hardcoded_versions_in_ingester_or_analysis_decision(self) -> None:
        ingester_src = (REPO_ROOT / "ingester.py").read_text(encoding="utf-8")
        self.assertIn("from constants import ANALYSIS_SCHEMA_VERSION, HARMONICS_SCHEMA_VERSION", ingester_src)
        self.assertNotIn("= '2'", ingester_src)
        self.assertNotIn("= '2.0'", ingester_src)

        decision_src = (REPO_ROOT / "orchestrator" / "dispatcher" / "analysis_decision.go").read_text(encoding="utf-8")
        self.assertNotIn("const AnalysisSchemaVersion", decision_src)
        self.assertNotIn("const RequiredHarmonicsSchemaVersion", decision_src)


if __name__ == "__main__":
    unittest.main()
