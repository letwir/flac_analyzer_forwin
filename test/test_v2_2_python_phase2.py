"""Architectural purity and decoupling tests for v2.2 Python Phase 2."""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class TestV22PythonPhase2(unittest.TestCase):
    def test_models_has_no_import_time_config_open_and_supports_injected_stereo(self):
        models_src = (PROJECT_ROOT / "models.py").read_text(encoding="utf-8")
        # Must not open config.toml eagerly at top level
        self.assertNotIn('with open(config_path, "rb")', models_src)

        from models import build_stem_context_from_separated, get_models_config

        # Explicit config override bypasses disk completely
        cfg = get_models_config({"models": {"n_mels": 128}})
        self.assertEqual(cfg["n_mels"], 128)

        # Injected custom stereo extractor decouples Demucs post-processing from stereo_spatial
        calls: list[tuple[tuple[int, ...], int]] = []

        def fake_stereo(arr: np.ndarray, sr: int) -> dict:
            calls.append((arr.shape, sr))
            return {"custom_width": 0.77}

        audio_in = np.ones((2, 512), dtype=np.float32)
        separated = {"vocals": np.ones((2, 512), dtype=np.float32) * 0.5}
        ctx = build_stem_context_from_separated(
            audio_in=audio_in,
            source_is_stereo=True,
            separated_stems=separated,
            stereo_extractor=fake_stereo,
            sr=44100,
        )
        self.assertEqual(ctx.stereo["mix"], {"custom_width": 0.77})
        self.assertEqual(ctx.stereo["vocals"], {"custom_width": 0.77})
        self.assertEqual(calls, [((2, 512), 44100), ((2, 512), 44100)])
        self.assertEqual(ctx.stems["mix"].y.shape, (512,))
        self.assertEqual(ctx.stems["vocals"].y.shape, (512,))

        # stereo_extractor=False disables stereo extraction completely
        ctx_no_stereo = build_stem_context_from_separated(
            audio_in=audio_in,
            source_is_stereo=False,
            separated_stems=separated,
            stereo_extractor=False,
            sr=44100,
        )
        self.assertEqual(ctx_no_stereo.stereo, {})

    def test_cpu_analyzer_dsp_modules_are_free_of_io_and_torch_imports(self):
        analyzer_dir = PROJECT_ROOT / "analyzer"
        forbidden_imports = {"torch", "psycopg2", "sqlite3", "subprocess"}
        excluded = {"tensor_dsp.py", "config_generator.py"}

        for py_file in sorted(analyzer_dir.glob("*.py")):
            if py_file.name in excluded:
                continue
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])
            leaked = imported & forbidden_imports
            self.assertFalse(
                leaked,
                f"{py_file.name} must remain pure CPU DSP without {sorted(leaked)}",
            )


if __name__ == "__main__":
    unittest.main()
