"""Regression tests for v2.2 Python Phase 0 bug fixes."""

from __future__ import annotations

import inspect
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class TestV22PythonPhase0(unittest.TestCase):
    def test_handle_decode_mix_always_reports_44100_sr(self):
        import demucs_daemon

        fake_handle = MagicMock()
        fake_handle.sample_rate = 96000
        fake_handle.channels = 2
        fake_handle.total_samples = 96000

        fake_y = np.zeros((44100, 2), dtype=np.float32)
        observed_sr: list[int] = []

        def fake_extract_stereo(audio, sr):
            observed_sr.append(sr)
            return {"lr_rms_balance_db": 0.0}

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            flac_dummy = tmp_path / "hi_res.flac"
            flac_dummy.write_bytes(b"fLaC")
            out_dir = tmp_path / "disk_cache"

            with (
                patch.object(demucs_daemon, "build_flac_handle", return_value=fake_handle),
                patch.object(demucs_daemon, "process_slice_with_seq_safety", return_value=(fake_y, "a" * 32)),
                patch("analyzer.stereo_spatial.extract_stereo_features", side_effect=fake_extract_stereo),
            ):
                resp = demucs_daemon.handle_decode_mix({
                    "flac_path": str(flac_dummy),
                    "storage_mode": "disk",
                    "temp_dir": str(out_dir),
                })

            self.assertEqual(resp["status"], "success")
            self.assertEqual(resp["sr"], 44100)
            self.assertEqual(observed_sr, [44100])

    def test_calc_hnr_nap_pure_numpy_without_torch(self):
        from analyzer.core import AudioContext
        from analyzer.librosa_dsp import _calc_hnr_nap

        src = inspect.getsource(_calc_hnr_nap)
        self.assertNotIn("import torch", src)

        sr = 44100
        t = np.arange(sr // 2, dtype=np.float32) / sr
        sine = np.sin(2.0 * np.pi * 220.0 * t).astype(np.float32)
        nap_sine = _calc_hnr_nap(AudioContext(y=sine, sr=sr, source="mix"))
        self.assertGreaterEqual(nap_sine, 0.95)
        self.assertLessEqual(nap_sine, 1.0)

        rng = np.random.default_rng(42)
        noise = rng.standard_normal(sr // 2).astype(np.float32)
        nap_noise = _calc_hnr_nap(AudioContext(y=noise, sr=sr, source="mix"))
        self.assertGreaterEqual(nap_noise, 0.0)
        self.assertLess(nap_noise, 0.25)

    def test_soundfile_fallback_md5_matches_flac_streaminfo_md5(self):
        import soundfile as sf
        from mutagen.flac import FLAC
        from flac_decode import decode_slice_soundfile_pcm_md5

        sr = 48000
        n = 4800
        t = np.arange(n, dtype=np.float32) / sr
        stereo = np.stack([0.4 * np.sin(2 * np.pi * 440 * t), 0.3 * np.cos(2 * np.pi * 660 * t)], axis=1)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for subtype in ("PCM_16", "PCM_24"):
                flac_path = tmp_path / f"sample_{subtype}.flac"
                sf.write(str(flac_path), stereo, sr, format="FLAC", subtype=subtype)
                expected_md5 = f"{FLAC(str(flac_path)).info.md5_signature:032x}"

                audio_44100, got_md5 = decode_slice_soundfile_pcm_md5(str(flac_path), 0, n)
                self.assertEqual(got_md5, expected_md5, f"{subtype} MD5 mismatch")
                self.assertEqual(audio_44100.dtype, np.float32)
                self.assertEqual(audio_44100.shape[1], 2)

    def test_zig_tag_builders_preserve_demucs_stems(self):
        from zig.repair_flac_tags import build_tags_for_file_group
        from zig.check_tag_consistency import build_expected_tags_for_rows

        features = {
            "mix": {
                "scalars": {"bpm": 128.0},
                "stereo": {"lr_rms_balance_db": 0.2},
            },
            "demucs": {
                "vocals": {
                    "scalars": {"bpm": 128.0, "rms_mean": 0.15},
                    "stereo": {"lr_rms_balance_db": -0.5},
                },
                "bass": {
                    "scalars": {"bpm": 128.0},
                },
            },
        }
        row = (1, "C:/music/song.flac", "a" * 32, {}, features, {"mood_happy": 0.8}, 1, None)

        repair_tags = build_tags_for_file_group([row])
        check_tags = build_expected_tags_for_rows([row])

        for tags in (repair_tags, check_tags):
            self.assertEqual(tags.get("LIBROSA_BPM"), "128")
            self.assertEqual(tags.get("STEREO_LR_BALANCE_DB"), "0.2")
            self.assertEqual(tags.get("DEMUCS_VOCALS_LIBROSA_BPM"), "128")
            self.assertEqual(tags.get("DEMUCS_VOCALS_STEREO_LR_BALANCE_DB"), "-0.5")
            self.assertEqual(tags.get("DEMUCS_BASS_LIBROSA_BPM"), "128")

    def test_ingester_dlq_persists_harmonics_column(self):
        src = (PROJECT_ROOT / "ingester.py").read_text(encoding="utf-8")
        self.assertIn("ALTER TABLE failed_payloads ADD COLUMN harmonics JSON", src)
        self.assertIn("harmonics_serialized", src)


if __name__ == "__main__":
    unittest.main()
