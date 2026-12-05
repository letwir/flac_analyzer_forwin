"""
analyzer/harmonics_chords.py
============================
H1: ビート同期クロマ + HMM/Viterbi スムージングによるコード列推定、
局所キー推定、およびディグリー（ローマ数字）変換の純粋関数群。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import librosa
import numpy as np

from constants import CHORDS_DIC, KEY_PROFILES, NOTES

# 24コードの固定順序 (C..B Major, Cm..Bm Minor)
CHORD_NAMES: list[str] = [f"{n}" for n in NOTES] + [f"{n}m" for n in NOTES]
CHORD_INDEX: dict[str, int] = {name: i for i, name in enumerate(CHORD_NAMES)}

_MAJOR_ROMAN = ["I", "bII", "II", "bIII", "III", "IV", "#IV", "V", "bVI", "VI", "bVII", "VII"]
_MINOR_ROMAN = ["I", "bII", "II", "bIII", "III", "IV", "#IV", "V", "bVI", "VI", "bVII", "VII"]


def _build_chord_templates() -> np.ndarray:
    """24 x 12 の L2正規化コードテンプレート行列を構築する。"""
    chords_dic: dict[str, list[str]] = CHORDS_DIC["chords_dic"]  # type: ignore[assignment]
    mat = np.zeros((len(CHORD_NAMES), 12), dtype=np.float64)
    for i, cname in enumerate(CHORD_NAMES):
        for note in chords_dic[cname]:
            mat[i, NOTES.index(note)] = 1.0
        norm = np.linalg.norm(mat[i])
        if norm > 1e-12:
            mat[i] /= norm
    return mat


CHORD_TEMPLATES: np.ndarray = _build_chord_templates()


def _build_transition_log_matrix(self_prob: float = 0.42) -> np.ndarray:
    """HMM 用 24x24 対数遷移行列（自己遷移高め + 五度圏・平行調を優先）。"""
    n = len(CHORD_NAMES)
    trans = np.full((n, n), 1.0, dtype=np.float64)
    for i in range(n):
        root_i = i % 12
        is_min_i = i >= 12
        for j in range(n):
            if i == j:
                continue
            root_j = j % 12
            is_min_j = j >= 12
            interval = (root_j - root_i) % 12
            # 完全5度/完全4度移動は音楽的に自然
            if interval in (5, 7):
                trans[i, j] += 2.5
            # 平行調 (C <-> Am)
            if (not is_min_i and is_min_j and interval == 9) or (
                is_min_i and not is_min_j and interval == 3
            ):
                trans[i, j] += 2.0
            # 同主調 (C <-> Cm)
            if interval == 0 and is_min_i != is_min_j:
                trans[i, j] += 1.2
            # 順次進行 (±2半音)
            if interval in (2, 10):
                trans[i, j] += 1.0

        row_off = trans[i].sum() - trans[i, i]
        trans[i] = trans[i] / row_off * (1.0 - self_prob)
        trans[i, i] = self_prob

    return np.log(np.clip(trans, 1e-12, 1.0))


TRANSITION_LOG_MAT: np.ndarray = _build_transition_log_matrix()


def chord_to_roman(chord: str, key_root: str, mode: str) -> str:
    """コード名と局所キー (例: 'C', 'major') からローマ数字ディグリー表記を返す。"""
    if key_root not in NOTES or not chord:
        return "?"
    is_minor_chord = chord.endswith("m")
    chord_root = chord[:-1] if is_minor_chord else chord
    if chord_root not in NOTES:
        return "?"

    semitone = (NOTES.index(chord_root) - NOTES.index(key_root)) % 12
    base = _MINOR_ROMAN[semitone] if mode == "minor" else _MAJOR_ROMAN[semitone]
    if is_minor_chord:
        # 接頭辞 b / # を保ったままローマ数字部分を小文字化
        prefix = base[0] if base[0] in ("b", "#") else ""
        numeral = base[len(prefix) :].lower()
        return f"{prefix}{numeral}"
    return base


def viterbi_decode_chords(
    beat_chroma: np.ndarray,
    self_prob: float = 0.42,
    emission_temp: float = 20.0,
) -> tuple[list[str], list[float]]:
    """
    ビート同期クロマ (12 x B) から HMM/Viterbi でコード列と信頼度を推定する。

    Returns:
        (chords, confidences)
    """
    if beat_chroma.ndim != 2 or beat_chroma.shape[0] != 12 or beat_chroma.shape[1] == 0:
        return [], []

    n_beats = beat_chroma.shape[1]
    n_states = len(CHORD_NAMES)

    # 各拍のクロマを L2 正規化
    norms = np.linalg.norm(beat_chroma, axis=0, keepdims=True)
    safe_chroma = np.where(norms > 1e-9, beat_chroma / np.where(norms > 1e-9, norms, 1.0), 0.0)

    # コサイン類似度: (24 x B)
    sim = np.clip(CHORD_TEMPLATES @ safe_chroma, 0.0, 1.0)
    # 対数尤度 (softmax 近似の温度スケーリング)
    log_emit = emission_temp * sim

    log_trans = (
        TRANSITION_LOG_MAT
        if abs(self_prob - 0.42) < 1e-9
        else _build_transition_log_matrix(self_prob=self_prob)
    )

    dp = np.zeros((n_states, n_beats), dtype=np.float64)
    backptr = np.zeros((n_states, n_beats), dtype=np.int32)
    dp[:, 0] = log_emit[:, 0]

    for t in range(1, n_beats):
        scores = dp[:, t - 1 : t] + log_trans  # (24, 24)
        best_prev = np.argmax(scores, axis=0)
        dp[:, t] = scores[best_prev, np.arange(n_states)] + log_emit[:, t]
        backptr[:, t] = best_prev

    path = np.zeros(n_beats, dtype=np.int32)
    path[-1] = int(np.argmax(dp[:, -1]))
    for t in range(n_beats - 2, -1, -1):
        path[t] = backptr[path[t + 1], t + 1]

    chords = [CHORD_NAMES[idx] for idx in path]
    confs = [round(float(sim[idx, t]), 4) for t, idx in enumerate(path)]
    return chords, confs


def estimate_local_keys(
    beat_chroma: np.ndarray,
    window_beats: int = 16,
    min_segment_beats: int = 8,
) -> list[tuple[str, str]]:
    """
    スライディングウィンドウ Krumhansl-Schmuckler で各拍の局所キー (root, mode) を推定する。
    チャタリング防止のため最小持続拍数未満の孤立区間を前後のキーに統合する。
    """
    if beat_chroma.ndim != 2 or beat_chroma.shape[0] != 12 or beat_chroma.shape[1] == 0:
        return []

    n_beats = beat_chroma.shape[1]
    half_w = max(1, window_beats // 2)

    # 24キーのプロファイル行列を事前計算
    key_labels: list[tuple[str, str]] = []
    key_mats: list[np.ndarray] = []
    for mode in ("major", "minor"):
        prof = np.array(KEY_PROFILES[mode], dtype=np.float64)
        prof /= np.linalg.norm(prof) + 1e-12
        for shift in range(12):
            key_labels.append((NOTES[shift], mode))
            key_mats.append(np.roll(prof, shift))
    key_mat = np.stack(key_mats, axis=0)  # (24, 12)

    raw_keys: list[tuple[str, str]] = []
    for t in range(n_beats):
        s = max(0, t - half_w)
        e = min(n_beats, t + half_w)
        avg = np.mean(beat_chroma[:, s:e], axis=1)
        norm = np.linalg.norm(avg)
        if norm < 1e-9:
            raw_keys.append(raw_keys[-1] if raw_keys else ("C", "major"))
            continue
        scores = key_mat @ (avg / norm)
        raw_keys.append(key_labels[int(np.argmax(scores))])

    # 最小持続拍数フィルタ（チャタリング除去）
    if n_beats <= min_segment_beats:
        # 曲全体で最頻キーに統一
        vals, counts = np.unique([f"{k}:{m}" for k, m in raw_keys], return_counts=True)
        top = str(vals[int(np.argmax(counts))]).split(":")
        return [(top[0], top[1])] * n_beats

    # ランレングス符号化して短い区間を直前（先頭なら直後）のキーへ吸収
    runs: list[list[Any]] = []
    for k in raw_keys:
        if runs and runs[-1][0] == k:
            runs[-1][1] += 1
        else:
            runs.append([k, 1])

    changed = True
    while changed and len(runs) > 1:
        changed = False
        for i, (k, length) in enumerate(runs):
            if length < min_segment_beats:
                if i > 0:
                    runs[i - 1][1] += length
                    runs.pop(i)
                else:
                    runs[1][1] += length
                    runs.pop(0)
                changed = True
                break

    smoothed: list[tuple[str, str]] = []
    for k, length in runs:
        smoothed.extend([k] * length)
    return smoothed[:n_beats]


def sync_chroma_to_beats(
    chroma_cqt: np.ndarray,
    beat_frames: np.ndarray,
    sr: int,
    hop_length: int = 512,
) -> tuple[np.ndarray, list[float]]:
    """
    フレーム単位の chroma_cqt (12 x T) をビート同期 (12 x B) に集約し、
    各拍の開始時刻 (time_sec) リストを返す。
    """
    n_frames = chroma_cqt.shape[1]
    if n_frames == 0:
        return np.zeros((12, 0), dtype=np.float64), []

    valid_beats = np.asarray(beat_frames, dtype=np.int32)
    valid_beats = valid_beats[(valid_beats >= 0) & (valid_beats < n_frames)]
    valid_beats = np.unique(valid_beats)

    if len(valid_beats) < 2:
        # ビート検出不能時は 0.5秒間隔の擬似拍にフォールバック
        step = max(1, int(round(0.5 * sr / hop_length)))
        valid_beats = np.arange(0, n_frames, step, dtype=np.int32)

    beat_chroma = librosa.util.sync(chroma_cqt, valid_beats, aggregate=np.median)
    # librosa.util.sync は先頭(0..valid_beats[0])を含める場合があるため列数を揃える
    n_cols = beat_chroma.shape[1]
    if n_cols == len(valid_beats) + 1:
        beat_chroma = beat_chroma[:, 1:]
        n_cols = beat_chroma.shape[1]

    frames_used = valid_beats[:n_cols]
    beat_times = [
        round(float(librosa.frames_to_time(int(f), sr=sr, hop_length=hop_length)), 4)
        for f in frames_used
    ]
    return np.asarray(beat_chroma, dtype=np.float64), beat_times


def extract_beat_chord_sequence(
    chroma_cqt: np.ndarray,
    beat_frames: np.ndarray,
    sr: int,
    hop_length: int = 512,
    self_prob: float = 0.42,
    window_beats: int = 16,
    min_key_beats: int = 8,
) -> tuple[list[dict[str, Any]], np.ndarray]:
    """
    ビート同期コード列とビート同期クロマ (12 x B) を一括生成する。
    """
    beat_chroma, beat_times = sync_chroma_to_beats(
        chroma_cqt=chroma_cqt,
        beat_frames=beat_frames,
        sr=sr,
        hop_length=hop_length,
    )
    if beat_chroma.shape[1] == 0:
        return [], beat_chroma

    chords, confs = viterbi_decode_chords(beat_chroma, self_prob=self_prob)
    local_keys = estimate_local_keys(
        beat_chroma,
        window_beats=window_beats,
        min_segment_beats=min_key_beats,
    )

    beat_chords: list[dict[str, Any]] = []
    for i, (t_sec, chord, conf, (k_root, k_mode)) in enumerate(
        zip(beat_times, chords, confs, local_keys)
    ):
        mode_short = "maj" if k_mode == "major" else "min"
        beat_chords.append(
            {
                "beat": i,
                "time_sec": t_sec,
                "chord": chord,
                "roman": chord_to_roman(chord, k_root, k_mode),
                "local_key": f"{k_root}:{mode_short}",
                "conf": conf,
            }
        )

    return beat_chords, beat_chroma
