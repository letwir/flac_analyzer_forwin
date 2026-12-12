"""
analyzer/harmonics_pipeline.py
==============================
H1〜H4 / v2.2 の全モジュールを統合し、raw.library_flac.harmonics (JSONB, schema_version="2.0") 用の
完全ペイロードを生成する純粋パイプライン関数（CPU 専用・VRAM 消費 0）。
"""

from __future__ import annotations

from typing import Any

import librosa
import numpy as np

from .harmonics_chords import extract_beat_chord_sequence, extract_passing_chords
from .harmonics_melody import compute_melodic_ic, compute_voice_leading_proxy
from .harmonics_metrics import compute_harmonic_summary
from .harmonics_structure import (
    detect_solo_sections,
    enrich_sections_with_harmonics,
    segment_beat_structure,
)

from constants import HARMONICS_SCHEMA_VERSION


def _sync_1d_to_beats(values: np.ndarray, beat_frames: np.ndarray, n_beats: int) -> np.ndarray:
    """1次元フレーム時系列 (RMS 等) をビート同期 (長さ n_beats) に集約する。"""
    if len(values) == 0 or n_beats == 0:
        return np.zeros(n_beats, dtype=np.float64)
    valid = np.asarray(beat_frames, dtype=np.int32)
    valid = valid[(valid >= 0) & (valid < len(values))]
    valid = np.unique(valid)
    if len(valid) < 2:
        return np.interp(
            np.linspace(0, len(values) - 1, n_beats),
            np.arange(len(values)),
            values,
        )
    synced = librosa.util.sync(values.reshape(1, -1), valid, aggregate=np.median)[0]
    if len(synced) == len(valid) + 1:
        synced = synced[1:]
    if len(synced) < n_beats:
        synced = np.pad(synced, (0, n_beats - len(synced)), mode="edge")
    return np.asarray(synced[:n_beats], dtype=np.float64)


def _to_mono_float32(y: np.ndarray) -> np.ndarray:
    arr = np.asarray(y, dtype=np.float32)
    if arr.ndim > 1:
        if arr.shape[0] <= 2:
            arr = np.mean(arr, axis=0)
        else:
            arr = np.mean(arr, axis=-1)
    return np.ascontiguousarray(arr, dtype=np.float32)


def _resample_fast(y: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    if orig_sr == target_sr or len(y) == 0:
        return y
    try:
        import soxr  # type: ignore[import-untyped]

        return np.ascontiguousarray(soxr.resample(y, float(orig_sr), float(target_sr)), dtype=np.float32)
    except Exception:
        return np.ascontiguousarray(
            librosa.resample(y, orig_sr=orig_sr, target_sr=target_sr), dtype=np.float32
        )


def _fold_cqt_to_chroma(cqt_mag: np.ndarray, bins_per_octave: int = 12) -> np.ndarray:
    """C1 始点・12 bins/oct の CQT 振幅スペクトログラムを 12次元クロマへ畳み込む。"""
    if cqt_mag.ndim != 2 or cqt_mag.shape[0] < bins_per_octave or cqt_mag.shape[1] == 0:
        return np.zeros((12, 0), dtype=np.float64)
    n_oct = cqt_mag.shape[0] // bins_per_octave
    trimmed = cqt_mag[: n_oct * bins_per_octave, :]
    chroma = np.sum(trimmed.reshape(n_oct, bins_per_octave, -1), axis=0)
    norms = np.linalg.norm(chroma, axis=0, keepdims=True)
    return np.where(norms > 1e-9, chroma / np.where(norms > 1e-9, norms, 1.0), 0.0)


def analyze_harmonics_payload(
    chroma_cqt: np.ndarray,
    beat_frames: np.ndarray,
    sr: int,
    hop_length: int = 512,
    duration_sec: float = 0.0,
    source: str = "other+bass",
    mix_rms: np.ndarray | None = None,
    vocal_rms: np.ndarray | None = None,
    stem_rms_map: dict[str, np.ndarray] | None = None,
    vocal_f0_hz: np.ndarray | list[float] | None = None,
    bass_f0_hz: np.ndarray | list[float] | None = None,
    bass_chroma: np.ndarray | None = None,
    cqt_mag: np.ndarray | None = None,
    include_subbeat: bool = True,
    extended_vocab: bool = True,
) -> dict[str, Any]:
    """
    H1〜H4 / v2.2 の全解析を実行し、raw.library_flac.harmonics JSONB (schema_version="2.0") 準拠の辞書を返す。
    """
    # H1 / v2.2: ビート同期拡張コード列 + テンション + 分数コード + 短期トニサイゼーション + ボイシング
    beat_chords, beat_chroma = extract_beat_chord_sequence(
        chroma_cqt=chroma_cqt,
        beat_frames=beat_frames,
        sr=sr,
        hop_length=hop_length,
        extended=extended_vocab,
        bass_chroma=bass_chroma,
        bass_f0_hz=bass_f0_hz,
        cqt_mag=cqt_mag,
    )
    n_beats = len(beat_chords)
    beat_times = [float(b["time_sec"]) for b in beat_chords]

    # v2.2: 半拍分解能の経過和音・経過ベース抽出
    passing_chords: list[dict[str, Any]] = []
    if include_subbeat and n_beats >= 2:
        passing_chords = extract_passing_chords(
            chroma_cqt=chroma_cqt,
            beat_frames=beat_frames,
            beat_chords=beat_chords,
            sr=sr,
            hop_length=hop_length,
            bass_chroma=bass_chroma,
            bass_f0_hz=bass_f0_hz,
            extended=extended_vocab,
        )

    # H2 / v2.2: IDyOM (品質対応) & 全和声指標サマリ
    summary = compute_harmonic_summary(
        beat_chords=beat_chords,
        beat_chroma=beat_chroma,
        duration_sec=duration_sec,
        passing_chords=passing_chords,
    )

    # H3: 楽曲構造 & ソロ区間検出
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
    sections = enrich_sections_with_harmonics(
        sections=sections,
        beat_chords=beat_chords,
        passing_chords=passing_chords,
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

    # H4: 旋律情報量 & 声部進行代理指標
    summary["melodic_ic"] = compute_melodic_ic(vocal_f0_hz)
    summary["voice_leading_proxy"] = compute_voice_leading_proxy(
        vocal_f0_hz=vocal_f0_hz,
        bass_f0_hz=bass_f0_hz,
        beat_chroma=beat_chroma,
    )

    return {
        "schema_version": HARMONICS_SCHEMA_VERSION,
        "source": source,
        "resolution": "beat+subbeat" if include_subbeat else "beat",
        "beat_count": n_beats,
        "summary": summary,
        "beat_chords": beat_chords,
        "passing_chords": passing_chords,
        "sections": sections,
        "solos": solos,
    }


def extract_harmonics_from_stems(
    stems_audio: dict[str, np.ndarray],
    sr: int,
    target_sr: int = 22050,
    hop_length: int = 512,
    include_subbeat: bool = True,
) -> dict[str, Any]:
    """
    Demucs ステム波形群 (または mix 単体) から CPU のみ（VRAM 0 MB）で
    v2.2 harmonics JSONB ペイロード全体を一括抽出する本番エントリポイント。
    """
    if not stems_audio:
        return analyze_harmonics_payload(
            chroma_cqt=np.zeros((12, 0), dtype=np.float64),
            beat_frames=np.zeros(0, dtype=np.int32),
            sr=target_sr,
            hop_length=hop_length,
            duration_sec=0.0,
            source="empty",
            include_subbeat=include_subbeat,
        )

    # 1. 全ステムをモノラル float32・target_sr (22050Hz) へ高速統一
    resampled: dict[str, np.ndarray] = {}
    for name, raw in stems_audio.items():
        mono = _to_mono_float32(raw)
        if len(mono) > 0:
            resampled[name] = _resample_fast(mono, sr, target_sr)

    if not resampled:
        return analyze_harmonics_payload(
            chroma_cqt=np.zeros((12, 0), dtype=np.float64),
            beat_frames=np.zeros(0, dtype=np.int32),
            sr=target_sr,
            hop_length=hop_length,
            duration_sec=0.0,
            source="empty",
            include_subbeat=include_subbeat,
        )

    min_len = min(len(v) for v in resampled.values())
    duration_sec = float(min_len / max(1, target_sr))

    # 2. 和声ターゲット波形の構築 (Demucs 和声系ステム優先、無ければ mix)
    harmonic_keys = [k for k in ("other", "guitar", "piano", "bass") if k in resampled]
    if harmonic_keys:
        y_harm = np.zeros(min_len, dtype=np.float32)
        for k in harmonic_keys:
            y_harm += resampled[k][:min_len]
        source_label = "+".join(harmonic_keys)
    else:
        fallback_key = "mix" if "mix" in resampled else next(iter(resampled.keys()))
        y_harm = resampled[fallback_key][:min_len]
        source_label = fallback_key

    # 3. ビートトラッキング (mix があれば mix、無ければ drums+harm)
    if "mix" in resampled:
        y_beat = resampled["mix"][:min_len]
    elif "drums" in resampled:
        y_beat = resampled["drums"][:min_len] + 0.5 * y_harm
    else:
        y_beat = y_harm

    _, beat_frames = librosa.beat.beat_track(
        y=y_beat, sr=target_sr, hop_length=hop_length, units="frames"
    )
    beat_frames = np.asarray(beat_frames, dtype=np.int32)

    # 4. 多オクターブ CQT (7オクターブ C1..B7 = 84 bins) を1パスで計算し、
    #    12次元 chroma_cqt とボイシング・レジスター統計の両方に利用する
    cqt_mag = np.abs(
        librosa.cqt(
            y=y_harm,
            sr=target_sr,
            hop_length=hop_length,
            fmin=float(librosa.note_to_hz("C1")),
            n_bins=84,
            bins_per_octave=12,
        )
    )
    chroma_cqt = _fold_cqt_to_chroma(cqt_mag, bins_per_octave=12)

    # 5. Demucs bass ステムの低域 CQT クロマ & F0 (分数コード・ベースライン・声部進行用)
    bass_chroma: np.ndarray | None = None
    bass_f0_hz: np.ndarray | None = None
    if "bass" in resampled:
        y_bass = resampled["bass"][:min_len]
        bass_cqt = np.abs(
            librosa.cqt(
                y=y_bass,
                sr=target_sr,
                hop_length=hop_length,
                fmin=float(librosa.note_to_hz("C1")),
                n_bins=36,
                bins_per_octave=12,
            )
        )
        bass_chroma = _fold_cqt_to_chroma(bass_cqt, bins_per_octave=12)
        try:
            bass_f0_hz = librosa.yin(
                y_bass,
                fmin=32.0,
                fmax=260.0,
                sr=target_sr,
                frame_length=2048,
                hop_length=hop_length,
            )
        except Exception:
            bass_f0_hz = None
    elif cqt_mag.shape[0] >= 24:
        # Demucs bass ステムが無い場合 (mix-only等) でも低域2オクターブ (C1..B2) からベース音を抽出する
        bass_chroma = _fold_cqt_to_chroma(cqt_mag[:24, :], bins_per_octave=12)

    # 6. Demucs vocals ステムの RMS & F0 (メロディ IC・ソロ検出・声部進行用)
    vocal_rms: np.ndarray | None = None
    vocal_f0_hz: np.ndarray | None = None
    if "vocals" in resampled:
        y_voc = resampled["vocals"][:min_len]
        vocal_rms = librosa.feature.rms(y=y_voc, hop_length=hop_length)[0]
        try:
            vocal_f0_hz = librosa.yin(
                y_voc,
                fmin=65.0,
                fmax=1046.5,
                sr=target_sr,
                frame_length=2048,
                hop_length=hop_length,
            )
            # 無音フレームの YIN ゴミ値を 0 へマスク
            n_f = min(len(vocal_f0_hz), len(vocal_rms))
            v_thresh = max(1e-4, float(np.percentile(vocal_rms, 25)) * 0.5)
            vocal_f0_hz = np.where(vocal_rms[:n_f] >= v_thresh, vocal_f0_hz[:n_f], 0.0)
        except Exception:
            vocal_f0_hz = None

    # 7. RMS マップ (構造・ソロ検出用)
    mix_rms = librosa.feature.rms(y=y_beat, hop_length=hop_length)[0]
    stem_rms_map: dict[str, np.ndarray] = {}
    for s_key in ("other", "guitar", "piano", "bass", "drums"):
        if s_key in resampled:
            stem_rms_map[s_key] = librosa.feature.rms(
                y=resampled[s_key][:min_len], hop_length=hop_length
            )[0]

    return analyze_harmonics_payload(
        chroma_cqt=chroma_cqt,
        beat_frames=beat_frames,
        sr=target_sr,
        hop_length=hop_length,
        duration_sec=duration_sec,
        source=source_label,
        mix_rms=mix_rms,
        vocal_rms=vocal_rms,
        stem_rms_map=stem_rms_map if stem_rms_map else None,
        vocal_f0_hz=vocal_f0_hz,
        bass_f0_hz=bass_f0_hz,
        bass_chroma=bass_chroma,
        cqt_mag=cqt_mag,
        include_subbeat=include_subbeat,
        extended_vocab=True,
    )
