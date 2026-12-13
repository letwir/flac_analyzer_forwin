"""Dedicated CUDA feature daemon. Startup fails rather than silently using CPU."""

import json
import logging
import os
import sys
import time
import traceback
from typing import Any

# Keep repository modules importable when launched as a script.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import gc
import numpy as np
import torch

from analyzer import extract_tensor_features
from infra.stem_io import (
    close_stem_samples as _close_stem_samples,
    nest_stem_features as _nest_stem_features,
    open_stem_samples as _open_stem_samples,
)


def handle_extract_gpu(payload: dict[str, Any], device: torch.device) -> dict[str, Any]:
    started, extracted, tensor_sec = time.perf_counter(), {}, 0.0
    for stem_name, info in payload["stems"].items():
        shm, y_np = _open_stem_samples(info)
        y_tensor = None
        try:
            step = time.perf_counter()
            with torch.no_grad():
                y_tensor = torch.from_numpy(np.require(y_np, requirements=["C", "W"]))
                extracted[stem_name] = extract_tensor_features(y_tensor, payload["sr"], device, spectro_path=info.get("spectro_path"))
            tensor_sec += time.perf_counter() - step
        finally:
            del y_tensor
            _close_stem_samples(shm, y_np)
    return {"status": "success", "tensor": _nest_stem_features(extracted), "profile": {"gpu_total_sec": time.perf_counter() - started, "tensor_sec": tensor_sec}}


# Reuse cuFFT plans across the stems of a single track while preventing the
# default 4096-entry cache from pinning multi-GB workspaces across track lengths.
_CUFFT_PLAN_CACHE_MAX_SIZE = 8
# Recycle the daemon after cleanup if PyTorch/WDDM still retains excessive VRAM.
_MAX_POST_CLEANUP_RESERVED_BYTES = 4 * 1024 * 1024 * 1024


def _configure_cuda_caches() -> None:
    cufft_cache = getattr(getattr(torch.backends, "cuda", None), "cufft_plan_cache", None)
    if cufft_cache is not None and hasattr(cufft_cache, "max_size"):
        cufft_cache.max_size = _CUFFT_PLAN_CACHE_MAX_SIZE


def _clear_cufft_plan_cache() -> None:
    cufft_cache = getattr(getattr(torch.backends, "cuda", None), "cufft_plan_cache", None)
    if cufft_cache is not None and hasattr(cufft_cache, "clear"):
        cufft_cache.clear()


def _should_recycle_after_cleanup(device: torch.device) -> bool:
    if device.type != "cuda" or not torch.cuda.is_available():
        return False
    reserved = torch.cuda.memory_reserved(device)
    if reserved > _MAX_POST_CLEANUP_RESERVED_BYTES:
        logging.warning(
            "recycling feature GPU daemon: post-cleanup reserved VRAM %.2f GiB exceeds %.2f GiB",
            reserved / (1024 ** 3),
            _MAX_POST_CLEANUP_RESERVED_BYTES / (1024 ** 3),
        )
        return True
    return False


def handle_cleanup_gpu(device: torch.device) -> dict[str, Any]:
    gc.collect()
    if device.type == "cuda" and torch.cuda.is_available():
        torch.cuda.synchronize(device)
        _clear_cufft_plan_cache()
    torch.cuda.empty_cache()
    return {"status": "success"}


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] [WorkerGPU] %(message)s", handlers=[logging.StreamHandler(sys.stderr)])
    if not torch.cuda.is_available():
        raise RuntimeError("feature GPU daemon requires CUDA; refusing CPU fallback")
    device = torch.device("cuda")
    _configure_cuda_caches()
    sys.stdout.write(json.dumps({"status": "ready", "role": "feature-gpu", "device": device.type}) + "\n")
    sys.stdout.flush()
    task_count = 0
    for line in sys.stdin:
        should_recycle = False
        try:
            req = json.loads(line)
            if req.get("action") == "ping":
                response = {"id": req.get("id", "ping"), "status": "pong"}
            elif req.get("action") == "extract_gpu":
                response = handle_extract_gpu(req["payload"], device)
                response["id"] = req.get("id", "unknown")
                task_count += 1
            elif req.get("action") == "cleanup_gpu":
                response = handle_cleanup_gpu(device)
                response["id"] = req.get("id", "unknown")
                should_recycle = _should_recycle_after_cleanup(device)
            else:
                response = {"id": req.get("id", "unknown"), "status": "error", "error": "GPU daemon only accepts extract_gpu"}
        except Exception as exc:
            logging.exception("request failed: %s", exc)
            response = {"id": req.get("id", "unknown") if "req" in locals() else "unknown", "status": "error", "error": str(exc), "traceback": traceback.format_exc()}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()
        if should_recycle or task_count >= 100:
            break


if __name__ == "__main__":
    main()
