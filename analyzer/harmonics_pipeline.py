"""
analyzer/harmonics_pipeline.py
==============================
H1〜H4 の全モジュールを統合し、raw.library_flac.harmonics (JSONB) 用の
完全なペイロード (schema_version="1.0") を生成する高レベルエントリポイント。
"""

from __future__ import annotations

from typing import Any

import librosa
import numpy as np

from .harmonics_chords import extract_beat_chord_sequence
from .harmonics_melody import compute_melodic_ic, compute_voice_leading_proxy
from .harmonics_metrics import compute_harmonic_summary
from .harmonics_structure import detect_solo_sections, segment_beat_structure


def _sync_1d_to_beats(values: np.ndarray, beat_frames: np.ndarray, n_beats: int) -> np.ndarray:
    """1次元フレーム時系列 (RMS 等) をビート同期 (長さ n_beats) に集約する。"""
    if len(values) == 0 or n_beats == 0:
        return np.zeros(n_beats, dtype=np.float64)
    valid = np.asarray(beat_frames, dtype=np.int32)
    valid = np.unique(valid[(valid >= 0) & (valid < len(values))])
    if len(valid) < 2:
        return np.interp(
            np.linspace(0, len(values) - 1, n_beats),
            np.arange(len(values)),
            values,
        )
    synced = librosa.util.sync(values[np.newaxis, :], valid, aggregate=np.mean)[0]
    if len(synced) == len(valid) + 1:
        synced = synced[1:]
    if len(synced) < n_beats:
        synced = np.pad(synced, (0, n_beats - len(synced)), mode="edge")
    return np.asarray(synced[:n_beats], dtype=np.float64)


def analyze_harmonics_payload(
    chroma_cqt: np.ndarray,
    beat_frames: np.ndarray,
    sr: int,
    hop_length: int = 512,
    duration_sec: float = 0.0,
    source: str = "mix",
    mix_rms: np.ndarray | None = None,
    vocal_rms: np.ndarray | None = None,
    stem_rms_map: dict[str, np.ndarray] | None = None,
    vocal_f0_hz: np.ndarray | list[float] | None = None,
    bass_f0_hz: np.ndarray | list[float] | None = None,
) -> dict[str, Any]:
    """
    H1〜H4 の全解析を実行し、raw.library_flac.harmonics JSONB スキーマ準拠の辞書を返す。
    """
    # H1: ビート同期コード列
    beat_chords, beat_chroma = extract_beat_chord_sequence(
        chroma_cqt=chroma_cqt,
        beat_frames=beat_frames,
        sr=sr,
        hop_length=hop_length,
    )
    n_beats = len(beat_chords)
    beat_times = [float(b["time_sec"]) for b in beat_chords]

    # H2: IDyOM Surprise + 和声複雑度指標群 + Tonal Tension
    summary = compute_harmonic_summary(
        beat_chords=beat_chords,
        beat_chroma=beat_chroma,
        duration_sec=duration_sec,
    )

    # H3: メロ・サビ構造 & ソロ区間検出
    beat_rms = (
        _sync_1d_to_beats(mix_rms, beat_frames, n_beats)
        if mix_rms is not None
        else np.mean(beat_chroma, axis=0) if n_beats > 0 else np.zeros(0)
    )
    vocal_beat_rms = (
        _sync_1d_to_beats(vocal_rms, beat_frames, n_beats)
        if vocal_rms is not None
        else None
    )
    sections = segment_beat_structure(
        beat_chroma=beat_chroma,
        beat_rms=beat_rms,
        beat_times=beat_times,
        vocal_beat_rms=vocal_beat_rms,
    )

    solos: list[dict[str, Any]] = []
    if vocal_beat_rms is not None and stem_rms_map:
        synced_stems = {
            k: _sync_1d_to_beats(v, beat_frames, n_beats)
            for k, v in stem_rms_map.items()
        }
        solos = detect_solo_sections(
            beat_times=beat_times,
            vocal_beat_rms=vocal_beat_rms,
            stem_beat_rms=synced_stems,
        )

    # H4: Melodic IC & Voice Leading Proxy
    summary["melodic_ic"] = compute_melodic_ic(vocal_f0_hz)
    summary["voice_leading_proxy"] = compute_voice_leading_proxy(
        vocal_f0_hz=vocal_f0_hz,
        bass_f0_hz=bass_f0_hz,
        beat_chroma=beat_chroma,
    )

    return {
        "schema_version": "1.0",
        "source": source,
        "summary": summary,
        "beat_chords": beat_chords,
        "sections": sections,
        "solos": solos,
    }
