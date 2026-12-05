"""
analyzer/harmonics_melody.py
============================
H4: 旋律情報量 (Melodic Information Content) および
声部進行代理指標 (Voice Leading Proxy: 外声部反行/斜行率 + クロマ滑らかさ) モジュール。
"""

from __future__ import annotations

import math

import numpy as np
from scipy.ndimage import median_filter


def _hz_to_midi_round(f0_hz: np.ndarray) -> np.ndarray:
    """有効な周波数 (50..2000Hz) を MIDI ノート番号 (整数) に変換し、無効値は -1 とする。"""
    arr = np.asarray(f0_hz, dtype=np.float64)
    midi = np.full(len(arr), -1, dtype=np.int32)
    valid = (arr >= 50.0) & (arr <= 2000.0) & np.isfinite(arr)
    if np.any(valid):
        midi[valid] = np.rint(69.0 + 12.0 * np.log2(arr[valid] / 440.0)).astype(np.int32)
    return midi


def extract_discrete_notes(f0_hz: np.ndarray, min_note_frames: int = 3) -> list[int]:
    """
    フレーム単位の F0 (Hz) をビブラート除去・ノートセグメンテーションし、
    離散 MIDI ノート番号のリストへ変換する。
    """
    midi = _hz_to_midi_round(f0_hz)
    if len(midi) < min_note_frames:
        return []

    # 有効区間に対して簡易メディアンフィルタ（3フレーム）でビブラート・スパイク抑制
    smoothed = midi.copy()
    valid_mask = midi >= 0
    if np.sum(valid_mask) >= 3:
        filt = median_filter(midi, size=3, mode="nearest")
        smoothed[valid_mask] = filt[valid_mask]

    notes: list[int] = []
    curr = -1
    run_len = 0
    for val in smoothed:
        v = int(val)
        if v < 0:
            if curr >= 0 and run_len >= min_note_frames:
                if not notes or notes[-1] != curr:
                    notes.append(curr)
            curr = -1
            run_len = 0
        elif v == curr:
            run_len += 1
        else:
            if curr >= 0 and run_len >= min_note_frames:
                if not notes or notes[-1] != curr:
                    notes.append(curr)
            curr = v
            run_len = 1

    if curr >= 0 and run_len >= min_note_frames:
        if not notes or notes[-1] != curr:
            notes.append(curr)

    return notes


def compute_melodic_ic(
    f0_hz: np.ndarray | list[float] | None,
    min_note_frames: int = 3,
    alpha: float = 0.5,
) -> float | None:
    """
    ボーカル F0 列からノート列を抽出し、音程差 (半音インターバル -12..+12) の
    オンライン bigram/unigram 自己情報量 (bits) の平均を返す。
    インスト曲などで有効ノートが 4 未満の場合は None を返す。
    """
    if f0_hz is None:
        return None
    notes = extract_discrete_notes(np.asarray(f0_hz, dtype=np.float64), min_note_frames=min_note_frames)
    if len(notes) < 4:
        return None

    # インターバル (-12..+12 -> 0..24 の 25クラス)
    n_classes = 25
    intervals = [max(-12, min(12, notes[i] - notes[i - 1])) + 12 for i in range(1, len(notes))]

    uni = np.full(n_classes, alpha, dtype=np.float64)
    bi = np.full((n_classes, n_classes), alpha, dtype=np.float64)

    ics: list[float] = []
    prev: int | None = None
    for iv in intervals:
        if prev is None:
            p_dist = uni / uni.sum()
        else:
            p_bi = bi[prev] / bi[prev].sum()
            p_uni = uni / uni.sum()
            p_dist = 0.7 * p_bi + 0.3 * p_uni

        ics.append(float(-math.log2(max(float(p_dist[iv]), 1e-12))))
        uni[iv] += 1.0
        if prev is not None:
            bi[prev, iv] += 1.0
        prev = iv

    return round(float(np.mean(ics)), 4)


def compute_voice_leading_proxy(
    vocal_f0_hz: np.ndarray | list[float] | None = None,
    bass_f0_hz: np.ndarray | list[float] | None = None,
    beat_chroma: np.ndarray | None = None,
) -> float:
    """
    声部進行代理指標 (0.0〜1.0):
    - 外声部 (vocals F0 vs bass F0) の反行 (Contrary) + 斜行 (Oblique) 比率による独立性
    - ビート同期クロマ隣接移動量による和声的滑らかさ
    の統合スコアを返す。
    """
    independence_score: float | None = None
    if vocal_f0_hz is not None and bass_f0_hz is not None:
        v_midi = _hz_to_midi_round(np.asarray(vocal_f0_hz, dtype=np.float64))
        b_midi = _hz_to_midi_round(np.asarray(bass_f0_hz, dtype=np.float64))
        n = min(len(v_midi), len(b_midi))
        if n >= 2:
            v_m = v_midi[:n]
            b_m = b_midi[:n]
            valid = (v_m[:-1] >= 0) & (v_m[1:] >= 0) & (b_m[:-1] >= 0) & (b_m[1:] >= 0)
            if np.any(valid):
                dv = v_m[1:][valid] - v_m[:-1][valid]
                db = b_m[1:][valid] - b_m[:-1][valid]
                # どちらも動いていないフレームは除外して運動を評価
                moving = (dv != 0) | (db != 0)
                if np.any(moving):
                    dv_m = dv[moving]
                    db_m = db[moving]
                    contrary = (dv_m * db_m) < 0
                    oblique = (dv_m == 0) ^ (db_m == 0)
                    # 反行に 1.0、斜行に 0.7 の重み
                    independence_score = float(np.mean(contrary.astype(np.float64) + 0.7 * oblique.astype(np.float64)))
                    independence_score = min(1.0, max(0.0, independence_score))

    smoothness_score: float | None = None
    if beat_chroma is not None and beat_chroma.ndim == 2 and beat_chroma.shape[1] >= 2:
        norms = np.linalg.norm(beat_chroma, axis=0, keepdims=True)
        normed = np.where(norms > 1e-9, beat_chroma / np.where(norms > 1e-9, norms, 1.0), 0.0)
        l1_diffs = np.mean(np.abs(np.diff(normed, axis=1)), axis=0)
        mean_l1 = float(np.mean(l1_diffs))
        smoothness_score = float(1.0 / (1.0 + mean_l1 * 2.0))

    if independence_score is not None and smoothness_score is not None:
        return round(0.6 * independence_score + 0.4 * smoothness_score, 4)
    if independence_score is not None:
        return round(independence_score, 4)
    if smoothness_score is not None:
        return round(smoothness_score, 4)
    return 0.0
