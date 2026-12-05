"""
analyzer/harmonics_metrics.py
=============================
H2: ビート同期コード列から IDyOM 型 Harmonic Surprise (Local / Prior / 統合),
Harmonic Uncertainty, Entropy, Rhythm, Modal Mixture, Modulation Density,
Loop Coverage, Chord Vocabulary, 機能和声バランス, および Tonal Tension を算出する。
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

import librosa
import numpy as np

from constants import KEY_PROFILES, NOTES

# 音楽理論・ポップス標準のディグリー語彙（24種 + その他）
ROMAN_VOCAB: list[str] = [
    "I", "bII", "II", "bIII", "III", "IV", "#IV", "V", "bVI", "VI", "bVII", "VII",
    "i", "bii", "ii", "biii", "iii", "iv", "#iv", "v", "bvi", "vi", "bvii", "vii",
]
ROMAN_INDEX: dict[str, int] = {r: i for i, r in enumerate(ROMAN_VOCAB)}

# ダイアトニック集合（24コード Maj/Min 語彙ベース）
DIATONIC_MAJOR = {"I", "ii", "iii", "IV", "V", "vi"}
DIATONIC_MINOR = {"i", "bIII", "iv", "v", "V", "bVI", "bVII"}

# 機能和声マッピング
TONIC_ROMANS = {"I", "i", "vi", "iii", "bIII", "bVI"}
SUBDOMINANT_ROMANS = {"IV", "iv", "ii", "bII"}
DOMINANT_ROMANS = {"V", "v", "VII", "vii", "bVII"}


def _build_prior_transition_matrix() -> np.ndarray:
    """
    LTM (Prior) 用のディグリー遷移確率行列 (24 x 24) を構築する。
    ポップス・機能和声の定番遷移（I->V, IV->V, V->I, V->vi, vi->IV, ii->V 等）に
    高い事前重みを与え、行正規化する。
    """
    n = len(ROMAN_VOCAB)
    # ベース平滑化重み（非ダイアトニック等にも極小確率を残す）
    mat = np.full((n, n), 0.15, dtype=np.float64)

    # 自己遷移（同一コード持続）
    for i in range(n):
        mat[i, i] = 4.0

    # 定番遷移ペア (from_roman, to_roman, weight)
    common_transitions = [
        # Major 機能和声 & 王道進行
        ("I", "V", 3.5), ("I", "IV", 3.5), ("I", "vi", 3.2), ("I", "ii", 1.8), ("I", "iii", 1.5),
        ("IV", "V", 4.0), ("IV", "I", 2.8), ("IV", "ii", 1.8), ("IV", "vi", 1.8), ("IV", "iii", 1.5),
        ("V", "I", 4.5), ("V", "vi", 3.2), ("V", "IV", 2.0), ("V", "iii", 1.5),
        ("vi", "IV", 3.8), ("vi", "ii", 2.8), ("vi", "V", 2.8), ("vi", "I", 2.0), ("vi", "iii", 1.8),
        ("ii", "V", 4.2), ("ii", "IV", 1.8), ("ii", "I", 1.5), ("ii", "vi", 1.5),
        ("iii", "vi", 3.5), ("iii", "IV", 3.0), ("iii", "ii", 1.5),
        # Minor 定番進行
        ("i", "bVI", 3.2), ("i", "bVII", 3.2), ("i", "iv", 3.2), ("i", "V", 2.8), ("i", "bIII", 2.5),
        ("bVI", "bVII", 3.8), ("bVI", "V", 2.8), ("bVI", "bIII", 2.5), ("bVI", "iv", 2.0),
        ("bVII", "i", 3.8), ("bVII", "bIII", 3.0), ("bVII", "bVI", 2.2), ("bVII", "I", 2.0),
        ("iv", "V", 3.5), ("iv", "i", 3.0), ("iv", "bVII", 2.5), ("iv", "bVI", 2.0),
        ("bIII", "bVI", 3.0), ("bIII", "bVII", 3.0), ("bIII", "iv", 2.2),
    ]
    for src, dst, w in common_transitions:
        mat[ROMAN_INDEX[src], ROMAN_INDEX[dst]] = w

    mat /= mat.sum(axis=1, keepdims=True)
    return mat


PRIOR_TRANS_MAT: np.ndarray = _build_prior_transition_matrix()
PRIOR_UNIGRAM: np.ndarray = np.mean(PRIOR_TRANS_MAT, axis=0)
PRIOR_UNIGRAM /= PRIOR_UNIGRAM.sum()


def compute_idyom_surprise(
    beat_chords: list[dict[str, Any]],
    alpha_local: float = 0.5,
    w_local: float = 0.5,
) -> dict[str, Any]:
    """
    各拍のディグリー列に対して IDyOM 型 (Local STM + Prior LTM) の
    Harmonic Surprise と Uncertainty (予測エントロピー) を計算し、
    beat_chords 各要素へ追記するとともに曲全体サマリを返す。
    """
    n_vocab = len(ROMAN_VOCAB)
    if not beat_chords:
        return {
            "harmonic_surprise_idyom": 0.0,
            "harmonic_surprise_local": 0.0,
            "harmonic_surprise_prior": 0.0,
            "harmonic_surprise_std": 0.0,
            "harmonic_surprise_max": 0.0,
            "harmonic_surprise_contrast": 0.0,
            "harmonic_uncertainty": 0.0,
        }

    # 曲内 STM 用カウント (1-gram + 2-gram)
    unigram_counts = np.full(n_vocab, alpha_local, dtype=np.float64)
    bigram_counts = np.full((n_vocab, n_vocab), alpha_local, dtype=np.float64)

    s_local_list: list[float] = []
    s_prior_list: list[float] = []
    s_idyom_list: list[float] = []
    uncert_list: list[float] = []

    w_prior = 1.0 - w_local
    prev_idx: int | None = None

    for item in beat_chords:
        roman = str(item.get("roman", "I"))
        curr_idx = ROMAN_INDEX.get(roman, 0)

        if prev_idx is None:
            p_local_dist = unigram_counts / unigram_counts.sum()
            p_prior_dist = PRIOR_UNIGRAM
        else:
            # Local は bigram と unigram の線形補間
            p_bi = bigram_counts[prev_idx] / bigram_counts[prev_idx].sum()
            p_uni = unigram_counts / unigram_counts.sum()
            p_local_dist = 0.75 * p_bi + 0.25 * p_uni
            p_prior_dist = PRIOR_TRANS_MAT[prev_idx]

        # IDyOM 幾何平均統合
        p_idyom_raw = np.power(np.clip(p_local_dist, 1e-12, 1.0), w_local) * np.power(
            np.clip(p_prior_dist, 1e-12, 1.0), w_prior
        )
        p_idyom_dist = p_idyom_raw / p_idyom_raw.sum()

        s_local = float(-math.log2(max(float(p_local_dist[curr_idx]), 1e-12)))
        s_prior = float(-math.log2(max(float(p_prior_dist[curr_idx]), 1e-12)))
        s_idyom = float(-math.log2(max(float(p_idyom_dist[curr_idx]), 1e-12)))
        uncert = float(-np.sum(p_idyom_dist * np.log2(np.clip(p_idyom_dist, 1e-12, 1.0))))

        item["surprise_local"] = round(s_local, 4)
        item["surprise_prior"] = round(s_prior, 4)
        item["surprise_idyom"] = round(s_idyom, 4)
        item["uncertainty"] = round(uncert, 4)

        s_local_list.append(s_local)
        s_prior_list.append(s_prior)
        s_idyom_list.append(s_idyom)
        uncert_list.append(uncert)

        # オンライン更新 (STM)
        unigram_counts[curr_idx] += 1.0
        if prev_idx is not None:
            bigram_counts[prev_idx, curr_idx] += 1.0
        prev_idx = curr_idx

    s_arr = np.array(s_idyom_list, dtype=np.float64)
    # Contrastive Surprise: 隣接拍での Surprise 下降幅 (高Surprise -> 低Surprise 解決) の平均正値
    if len(s_arr) > 1:
        drops = np.maximum(0.0, s_arr[:-1] - s_arr[1:])
        contrast = float(np.mean(drops))
    else:
        contrast = 0.0

    return {
        "harmonic_surprise_idyom": round(float(np.mean(s_arr)), 4),
        "harmonic_surprise_local": round(float(np.mean(s_local_list)), 4),
        "harmonic_surprise_prior": round(float(np.mean(s_prior_list)), 4),
        "harmonic_surprise_std": round(float(np.std(s_arr)), 4),
        "harmonic_surprise_max": round(float(np.max(s_arr)), 4),
        "harmonic_surprise_contrast": round(contrast, 4),
        "harmonic_uncertainty": round(float(np.mean(uncert_list)), 4),
    }


def compute_loop_coverage(chords: list[str], candidate_lengths: tuple[int, ...] = (4, 8, 16, 32)) -> float:
    """同一コード列パターンの反復によってカバーされる拍の割合 (0.0〜1.0) を算出する。"""
    n = len(chords)
    if n < 8:
        return 0.0

    covered = np.zeros(n, dtype=bool)
    for L in candidate_lengths:
        if n < 2 * L:
            continue
        seen: dict[tuple[str, ...], list[int]] = {}
        for i in range(0, n - L + 1):
            pat = tuple(chords[i : i + L])
            seen.setdefault(pat, []).append(i)
        for positions in seen.values():
            # 重ならない出現が2回以上あるパターンをループとして認定
            non_overlapping: list[int] = []
            for pos in positions:
                if not non_overlapping or pos >= non_overlapping[-1] + L:
                    non_overlapping.append(pos)
            if len(non_overlapping) >= 2:
                for pos in non_overlapping:
                    covered[pos : pos + L] = True

    return round(float(np.mean(covered)), 4)


def compute_tonal_tension(
    beat_chroma: np.ndarray,
    beat_chords: list[dict[str, Any]],
) -> dict[str, float]:
    """
    ビート同期クロマ (12 x B) から Tonnetz 6次元座標を求め、
    主調中心からの距離 (tonal_tension) と隣接拍の移動距離 (tonal_momentum) を算出する。
    """
    n_beats = beat_chroma.shape[1] if beat_chroma.ndim == 2 else 0
    if n_beats == 0 or not beat_chords:
        return {"tonal_tension_mean": 0.0, "tonal_momentum_mean": 0.0}

    tonnetz = librosa.feature.tonnetz(chroma=beat_chroma)  # (6, B)
    tonnetz = np.nan_to_num(tonnetz, nan=0.0, posinf=0.0, neginf=0.0)

    # 曲全体の重心（主調中心の近似）
    key_center = np.mean(tonnetz, axis=1, keepdims=True)  # (6, 1)
    tensions = np.linalg.norm(tonnetz - key_center, axis=0)  # (B,)

    if n_beats > 1:
        diffs = np.diff(tonnetz, axis=1, prepend=tonnetz[:, :1])
        momenta = np.linalg.norm(diffs, axis=0)
    else:
        momenta = np.zeros(n_beats, dtype=np.float64)

    for i, item in enumerate(beat_chords[:n_beats]):
        item["tonal_tension"] = round(float(tensions[i]), 4)
        item["tonal_momentum"] = round(float(momenta[i]), 4)

    return {
        "tonal_tension_mean": round(float(np.mean(tensions)), 4),
        "tonal_momentum_mean": round(float(np.mean(momenta)), 4),
    }


def compute_harmonic_summary(
    beat_chords: list[dict[str, Any]],
    beat_chroma: np.ndarray | None = None,
    duration_sec: float = 0.0,
) -> dict[str, Any]:
    """
    H2 の全和声指標を一括算出し、beat_chords 各拍へ Surprise / Tension を追記した上で
    summary 辞書を返す。
    """
    n = len(beat_chords)
    if n == 0:
        return {
            **compute_idyom_surprise([]),
            "harmonic_entropy": 0.0,
            "harmonic_rhythm": 0.0,
            "modal_mixture_rate": 0.0,
            "modulation_density": 0.0,
            "loop_coverage": 0.0,
            "chord_vocab_size": 0,
            "chord_ttr": 0.0,
            "tonic_ratio": 0.0,
            "subdominant_ratio": 0.0,
            "dominant_ratio": 0.0,
            "authentic_cadence_rate": 0.0,
            "deceptive_cadence_rate": 0.0,
            "tonal_tension_mean": 0.0,
            "tonal_momentum_mean": 0.0,
        }

    # 1. IDyOM Surprise & Uncertainty
    summary = compute_idyom_surprise(beat_chords)

    chords = [str(b["chord"]) for b in beat_chords]
    romans = [str(b["roman"]) for b in beat_chords]
    local_keys = [str(b["local_key"]) for b in beat_chords]

    # 2. Harmonic Entropy
    counts = Counter(chords)
    probs = np.array([c / n for c in counts.values()], dtype=np.float64)
    harmonic_entropy = float(-np.sum(probs * np.log2(np.clip(probs, 1e-12, 1.0))))
    if abs(harmonic_entropy) < 1e-12:
        harmonic_entropy = 0.0

    # 3. Harmonic Rhythm (拍あたりのコード変化率)
    changes = sum(1 for i in range(1, n) if chords[i] != chords[i - 1])
    harmonic_rhythm = changes / max(1, n - 1) if n > 1 else 0.0

    # 4. Modal Mixture Rate (局所キーのダイアトニック外占有率)
    non_diatonic = 0
    for r, lk in zip(romans, local_keys):
        diatonic_set = DIATONIC_MINOR if lk.endswith(":min") else DIATONIC_MAJOR
        if r not in diatonic_set:
            non_diatonic += 1
    modal_mixture_rate = non_diatonic / n

    # 5. Modulation Density (1分あたりの転調回数)
    mod_count = sum(1 for i in range(1, n) if local_keys[i] != local_keys[i - 1])
    if duration_sec <= 0.0 and n >= 2:
        duration_sec = max(1.0, float(beat_chords[-1]["time_sec"]) - float(beat_chords[0]["time_sec"]))
    duration_min = max(duration_sec / 60.0, 1e-3)
    modulation_density = mod_count / duration_min

    # 6. Loop Coverage
    loop_coverage = compute_loop_coverage(chords)

    # 7. Chord Vocabulary
    vocab_size = len(counts)
    chord_ttr = vocab_size / max(1, changes + 1)

    # 8. 機能和声バランス & 終止率
    tonic_ratio = sum(1 for r in romans if r in TONIC_ROMANS) / n
    subdom_ratio = sum(1 for r in romans if r in SUBDOMINANT_ROMANS) / n
    dom_ratio = sum(1 for r in romans if r in DOMINANT_ROMANS) / n

    # コード変化イベント列での終止率
    event_romans = [romans[0]] + [romans[i] for i in range(1, n) if chords[i] != chords[i - 1]]
    n_trans = max(1, len(event_romans) - 1)
    auth_cad = sum(
        1
        for i in range(len(event_romans) - 1)
        if event_romans[i] == "V" and event_romans[i + 1] in ("I", "i")
    )
    decep_cad = sum(
        1
        for i in range(len(event_romans) - 1)
        if event_romans[i] == "V" and event_romans[i + 1] in ("vi", "bVI")
    )

    summary.update(
        {
            "harmonic_entropy": round(harmonic_entropy, 4),
            "harmonic_rhythm": round(harmonic_rhythm, 4),
            "modal_mixture_rate": round(modal_mixture_rate, 4),
            "modulation_density": round(modulation_density, 4),
            "loop_coverage": loop_coverage,
            "chord_vocab_size": vocab_size,
            "chord_ttr": round(chord_ttr, 4),
            "tonic_ratio": round(tonic_ratio, 4),
            "subdominant_ratio": round(subdom_ratio, 4),
            "dominant_ratio": round(dom_ratio, 4),
            "authentic_cadence_rate": round(auth_cad / n_trans, 4),
            "deceptive_cadence_rate": round(decep_cad / n_trans, 4),
        }
    )

    # 9. Tonal Tension
    if beat_chroma is not None and beat_chroma.shape[1] > 0:
        summary.update(compute_tonal_tension(beat_chroma, beat_chords))
    else:
        summary.update({"tonal_tension_mean": 0.0, "tonal_momentum_mean": 0.0})

    return summary
