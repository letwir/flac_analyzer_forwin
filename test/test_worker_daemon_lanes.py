import unittest
from pathlib import Path
from unittest.mock import patch

from worker import worker_cpu_daemon


class WorkerDaemonLaneTests(unittest.TestCase):
    def test_cpu_daemon_has_no_torch_import_and_forces_hidden_cuda(self):
        source = (Path(__file__).resolve().parents[1] / "worker" / "worker_cpu_daemon.py").read_text(encoding="utf-8")
        self.assertIn('os.environ["CUDA_VISIBLE_DEVICES"] = "-1"', source)
        self.assertNotIn("import torch", source)

    def test_cpu_lane_releases_stem_handles_when_librosa_fails(self):
        class FakeShm:
            closed = False

            def close(self):
                self.closed = True

        class FakeContext:
            cleared = False

            def clear(self):
                self.cleared = True

        shm = FakeShm()
        context = FakeContext()
        payload = {
            "sr": 44100,
            "stems": {"mix": {"shape": [1, 1], "dtype": "float32"}},
        }
        with (
            patch.object(worker_cpu_daemon, "_open_stem_samples", return_value=(shm, object())),
            patch.object(worker_cpu_daemon, "AudioContext", return_value=context),
            patch.object(worker_cpu_daemon.librosa_extractor, "run", side_effect=RuntimeError("boom")),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                worker_cpu_daemon.handle_extract_cpu(payload, {})

        self.assertTrue(context.cleared)
        self.assertTrue(shm.closed)


if __name__ == "__main__":
    unittest.main()
