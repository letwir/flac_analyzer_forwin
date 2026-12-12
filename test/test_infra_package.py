"""Unit tests for the v2.2 shared infra/ package."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from infra.config import get_database_url, load_config_toml
from infra.feature_tags import extract_tag_inputs_from_db_features
from infra.stem_io import close_stem_samples, nest_stem_features, open_stem_samples


class TestInfraPackage(unittest.TestCase):
    def test_load_config_toml_and_get_database_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text('[database]\nurl = "postgres://u:p@localhost/db"\n', encoding="utf-8")
            cfg = load_config_toml(cfg_path)
            self.assertEqual(get_database_url(cfg), "postgres://u:p@localhost/db")

    def test_stem_io_disk_mmap_and_nesting(self):
        with tempfile.TemporaryDirectory() as tmp:
            npy_path = Path(tmp) / "mix.npy"
            arr = np.linspace(-0.5, 0.5, 64, dtype=np.float32)
            np.save(str(npy_path), arr)

            shm, loaded = open_stem_samples({"storage_type": "file", "file_path": str(npy_path)})
            try:
                self.assertIsNone(shm)
                np.testing.assert_allclose(loaded, arr)
            finally:
                close_stem_samples(shm, loaded)

        nested = nest_stem_features({"mix": {"bpm": 120}, "vocals": {"rms": 0.4}, "bass": {"rms": 0.5}})
        self.assertEqual(nested["mix"], {"bpm": 120})
        self.assertEqual(nested["demucs"], {"vocals": {"rms": 0.4}, "bass": {"rms": 0.5}})

    def test_extract_tag_inputs_preserves_mix_and_demucs(self):
        features = {
            "mix": {"scalars": {"bpm": 118}, "stereo": {"lr_rms_balance_db": 0.1}, "spectral_flux": 0.5},
            "demucs": {"vocals": {"scalars": {"bpm": 118}, "stereo": {"lr_rms_balance_db": -0.2}, "hnr_db": 12.0}},
        }
        lib, ess, ten = extract_tag_inputs_from_db_features(features, {"mood": 0.9})
        self.assertEqual(ess, {"predictions": {"mood": 0.9}})
        self.assertEqual(lib["mix"]["scalars"], {"bpm": 118})
        self.assertEqual(lib["mix"]["stereo"], {"lr_rms_balance_db": 0.1})
        self.assertEqual(ten["mix"], {"spectral_flux": 0.5})
        self.assertEqual(lib["demucs"]["vocals"]["stereo"], {"lr_rms_balance_db": -0.2})
        self.assertEqual(ten["demucs"]["vocals"], {"hnr_db": 12.0})


if __name__ == "__main__":
    unittest.main()
