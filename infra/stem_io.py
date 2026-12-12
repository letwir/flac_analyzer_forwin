"""Shared stem waveform SHM/mmap attachment, teardown, and nesting helpers."""

from __future__ import annotations

import os
from typing import Any

import numpy as np

import shm_interop


def open_stem_samples(info: dict[str, Any]) -> tuple[Any, np.ndarray]:
    """Open one stem waveform from disk mmap or Windows shared memory (read-only)."""
    if info.get("storage_type", "shm") == "file" and info.get("file_path") and os.path.exists(info["file_path"]):
        return None, np.load(info["file_path"], mmap_mode="r")
    return shm_interop.attach_shm_read_only(
        info.get("shm_tag", ""),
        tuple(info["shape"]),
        info["dtype"],
        file_size=info.get("file_size", 0),
    )


def close_stem_samples(shm: Any, y_np: np.ndarray) -> None:
    """Release SHM view and/or numpy memmap file handle deterministically."""
    try:
        if shm is not None:
            shm.close()
    finally:
        mmap_handle = getattr(y_np, "_mmap", None)
        if mmap_handle is not None:
            mmap_handle.close()


def nest_stem_features(extracted: dict[str, Any]) -> dict[str, Any]:
    """Project flat stem->features map into canonical {'mix': ..., 'demucs': {...}} layout."""
    nested: dict[str, Any] = {"demucs": {}}
    for stem_name, features in extracted.items():
        (nested if stem_name == "mix" else nested["demucs"])[stem_name] = features
    return nested
