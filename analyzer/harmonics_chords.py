"""
analyzer/harmonics_chords.py
============================
H1 / v2.2: ビート同期（＋半拍細分）クロマ + HMM/Viterbi スムージングによる拡張コード列推定、
残差テンション検出、Demucs bass 連動分数コード推定、長短2スケール局所キー・トニサイゼーション推定、
セカンダリードミナント/借用和音分類、および多オクターブ CQT ボイシング・レジスター統計の純粋関数群。
"""

from __future__ import annotations

import math
from typing import Any

import librosa
import numpy as np

from constants import CHORDS_DIC, KEY_PROFILES, NOTES

# ──────────────────────────────────────────────────────────────────────
# 後方互換 24コード語彙 (v2.1 テスト・外部参照用)
# ──────────────────────────────────────────────────────────────────────
CHORD_NAMES: list[str] = [f"{n}" for n in NOTES] + [f"{n}m" for n in NOTES]
CHORD_INDEX: dict[str, int] = {name: i for i, name in enumerate(CHORD_NAMES)}

_MAJOR_ROMAN = ["I", "bII", "II", "bIII", "III", "IV", "#IV", "V", "bVI", "VI", "bVII", "VII"]
_MINOR_ROMAN = ["I", "bII", "II", "bIII", "III", "IV", "#IV", "V", "bVI", "VI", "bVII", "VII"]

# ──────────────────────────────────────────────────────────────────────
# v2.2 拡張和音語彙 (12 root x 11 quality + "N" = 133 状態)
# ──────────────────────────────────────────────────────────────────────
# (quality_suffix, semitone_intervals, tone_weights, parsimony_bonus, is_minor_like)
EXTENDED_QUALITY_SPECS: list[tuple[str, tuple[int, ...], tuple[float, ...], float, bool]] = [
    ("", (0, 4, 7), (1.00, 0.95, 0.90), 0.030, False),
    ("m", (0, 3, 7), (1.00, 0.95, 0.90), 0.030, True),
    ("7", (0, 4, 7, 10), (1.00, 0.95, 0.90, 0.88), 0.000, False),
    ("maj7", (0, 4, 7, 11), (1.00, 0.95, 0.90, 0.88), 0.000, False),
    ("m7", (0, 3, 7, 10), (1.00, 0.95, 0.90, 0.88), 0.000, True),
    ("dim", (0, 3, 6), (1.00, 0.95, 0.95), -0.010, True),
    ("dim7", (0, 3, 6, 9), (1.00, 0.95, 0.95, 0.88), -0.010, True),
    ("m7b5", (0, 3, 6, 10), (1.00, 0.95, 0.95, 0.88), -0.010, True),
    ("aug", (0, 4, 8), (1.00, 0.95, 0.95), -0.010, False),
    ("sus4", (0, 5, 7), (1.00, 0.95, 0.90), -0.010, False),
    ("sus2", (0, 2, 7), (1.00, 0.95, 0.90), -0.010, False),
]

QUALITY_INTERVALS: dict[str, tuple[int, ...]] = {
    q: intervals for q, intervals, _, _, _ in EXTENDED_QUALITY_SPECS
}
SEVENTH_QUALITIES: frozenset[str] = frozenset({"7", "maj7", "m7", "dim7", "m7b5"})
MINOR_LIKE_QUALITIES: frozenset[str] = frozenset({"m", "m7", "dim", "dim7", "m7b5"})

EXTENDED_CHORD_NAMES: list[str] = [
    f"{note}{q}" for q, _, _, _, _ in EXTENDED_QUALITY_SPECS for note in NOTES
] + ["N"]
EXTENDED_CHORD_INDEX: dict[str, int] = {name: i for i, name in enumerate(EXTENDED_CHORD_NAMES)}
EXTENDED_CHORD_META: list[tuple[int, str, bool]] = [
    (root_idx, q, is_min)
    for q, _, _, _, is_min in EXTENDED_QUALITY_SPECS
    for root_idx in range(12)
] + [(-1, "N", False)]


def _build_chord_templates() -> np.ndarray:
    """後方互換 24 x 12 の L2正規化コードテンプレート行列を構築する。"""
    chords_dic: dict[str, list[str]] = CHORDS_DIC["chords_dic"]  # type: ignore[assignment]
    mat = np.zeros((len(CHORD_NAMES), 12), dtype=np.float64)
    for i, cname in enumerate(CHORD_NAMES):
        for note in chords_dic[cname]:
            mat[i, NOTES.index(note)] = 1.0
        norm = np.linalg.norm(mat[i])
        if norm > 1e-12:
            mat[i] /= norm
    return mat


def _build_extended_chord_templates() -> tuple[np.ndarray, np.ndarray]:
    """
    v2.2 拡張 133 x 12 の L2正規化コードテンプレート行列と
    各状態の簡潔性事前バイアス (parsimony_bonus) ベクトルを構築する。
    """
    n_states = len(EXTENDED_CHORD_NAMES)
    mat = np.zeros((n_states, 12), dtype=np.float64)
    bonuses = np.zeros(n_states, dtype=np.float64)
    idx = 0
    for _, intervals, weights, bonus, _ in EXTENDED_QUALITY_SPECS:
        for root_idx in range(12):
            for iv, w in zip(intervals, weights):
                mat[idx, (root_idx + iv) % 12] = w
            norm = np.linalg.norm(mat[idx])
            if norm > 1e-12:
                mat[idx] /= norm
            bonuses[idx] = bonus
            idx += 1
    # 最後の状態 "N" はテンプレート 0（無音/低信頼度時に別途スコア付与）
    bonuses[-1] = 0.0
    return mat, bonuses


CHORD_TEMPLATES: np.ndarray = _build_chord_templates()
EXTENDED_CHORD_TEMPLATES, EXTENDED_PARSIMONY_BONUS = _build_extended_chord_templates()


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
            if interval in (5, 7):
                trans[i, j] += 2.5
            if (not is_min_i and is_min_j and interval == 9) or (
                is_min_i and not is_min_j and interval == 3
            ):
                trans[i, j] += 2.0
            if interval == 0 and is_min_i != is_min_j:
                trans[i, j] += 1.2
            if interval in (2, 10):
                trans[i, j] += 1.0

        row_off = trans[i].sum() - trans[i, i]
        trans[i] = trans[i] / row_off * (1.0 - self_prob)
        trans[i, i] = self_prob

    return np.log(np.clip(trans, 1e-12, 1.0))


def _build_extended_transition_log_matrix(self_prob: float = 0.42) -> np.ndarray:
    """
    HMM 用 133x133 対数遷移行列。
    五度圏進行（特に V7/7 -> I, ii7 -> V7）、平行調、同ルート品質変化（sus4 -> maj, maj -> 7 等）、
    半音経過（dim/dim7 -> 半音上）を音楽理論的に優遇する。
    """
    n = len(EXTENDED_CHORD_NAMES)
    trans = np.full((n, n), 1.0, dtype=np.float64)
    for i in range(n):
        root_i, q_i, is_min_i = EXTENDED_CHORD_META[i]
        for j in range(n):
            if i == j:
                continue
            root_j, q_j, is_min_j = EXTENDED_CHORD_META[j]
            if root_i < 0 or root_j < 0:
                trans[i, j] = 0.6
                continue

            interval = (root_j - root_i) % 12
            # 強進行: 下行5度 / 上行4度 (interval == 5, 例 G7 -> C, Dm7 -> G7)
            if interval == 5:
                trans[i, j] += 3.2 if q_i in ("7", "m7", "m7b5") else 2.5
            elif interval == 7:
                trans[i, j] += 2.2
            # 平行調 (C <-> Am / Am7)
            if (not is_min_i and is_min_j and interval == 9) or (
                is_min_i and not is_min_j and interval == 3
            ):
                trans[i, j] += 1.8
            # 同ルート品質変化 (sus4 -> maj, maj -> 7, m -> m7 等)
            if interval == 0:
                trans[i, j] += 2.2 if (q_i in ("sus4", "sus2") and q_j in ("", "7")) else 1.4
            # 導音・経過 dim/dim7 の半音上解決 (C#dim7 -> Dm, Bdim -> C)
            if q_i in ("dim", "dim7", "m7b5") and interval == 1:
                trans[i, j] += 2.8
            # 順次進行 (±2半音)
            if interval in (2, 10):
                trans[i, j] += 1.0

        row_off = trans[i].sum() - trans[i, i]
        trans[i] = trans[i] / max(row_off, 1e-12) * (1.0 - self_prob)
        trans[i, i] = self_prob

    return np.log(np.clip(trans, 1e-12, 1.0))


TRANSITION_LOG_MAT: np.ndarray = _build_transition_log_matrix()
EXTENDED_TRANSITION_LOG_MAT: np.ndarray = _build_extended_transition_log_matrix()


def parse_chord_symbol(chord: str) -> tuple[str, str, str | None]:
    """
    コード記号 (例: 'C', 'Am7', 'F#m7b5', 'G7/B', 'N') を
    (root, quality, bass_note) へ分解する。
    """
    if not chord or chord == "N":
        return ("", "N", None)
    base = chord
    bass: str | None = None
    if "/" in chord:
        base, bass_raw = chord.split("/", 1)
        bass = bass_raw if bass_raw in NOTES else None

    if len(base) >= 2 and base[:2] in NOTES:
        root = base[:2]
        quality = base[2:]
    elif len(base) >= 1 and base[:1] in NOTES:
        root = base[:1]
        quality = base[1:]
    else:
        return ("", "", bass)
    return (root, quality, bass)


def chord_to_roman(chord: str, key_root: str, mode: str) -> str:
    """コード名（三和音・拡張和音両対応）と局所キーからローマ数字ディグリー表記を返す。"""
    if chord == "N":
        return "N"
    if key_root not in NOTES or not chord:
        return "?"
    chord_root, quality, _ = parse_chord_symbol(chord)
    if chord_root not in NOTES:
        return "?"

    semitone = (NOTES.index(chord_root) - NOTES.index(key_root)) % 12
    base = _MINOR_ROMAN[semitone] if mode == "minor" else _MAJOR_ROMAN[semitone]
    prefix = base[0] if base[0] in ("b", "#") else ""
    numeral_upper = base[len(prefix) :]

    if quality == "":
        return f"{prefix}{numeral_upper}"
    if quality == "m":
        return f"{prefix}{numeral_upper.lower()}"
    if quality == "7":
        return f"{prefix}{numeral_upper}7"
    if quality == "maj7":
        return f"{prefix}{numeral_upper}maj7"
    if quality == "m7":
        return f"{prefix}{numeral_upper.lower()}7"
    if quality == "dim":
        return f"{prefix}{numeral_upper.lower()}°"
    if quality == "dim7":
        return f"{prefix}{numeral_upper.lower()}°7"
    if quality == "m7b5":
        return f"{prefix}{numeral_upper.lower()}ø7"
    if quality == "aug":
        return f"{prefix}{numeral_upper}+"
    if quality in ("sus4", "sus2"):
        return f"{prefix}{numeral_upper}{quality}"
    return f"{prefix}{numeral_upper}{quality}"


def roman_to_base_24(roman: str) -> str:
    """
    拡張ディグリー (例: 'V7', 'ii7', 'Imaj7', 'viiø7', 'bVI+') を
    24種コアディグリー ('V', 'ii', 'I', 'vii', 'bVI') に正規化する。
    """
    if not roman or roman in ("?", "N"):
        return roman or "?"
    # 末尾の品質装飾を除去
    r = roman
    for suffix in ("maj7", "sus4", "sus2", "ø7", "°7", "°", "+", "7"):
        if r.endswith(suffix):
            r = r[: -len(suffix)]
            break
    return r


def classify_chord_function(
    chord: str,
    key_root: str,
    mode: str,
    next_chord: str | None = None,
) -> tuple[bool, str | None]:
    """
    コードが「借用和音 / 非ダイアトニック」か、および「セカンダリードミナント / 副導音和音」かを分類する。

    Returns:
        (is_borrowed, secondary_function)
        例: C major の D7 -> G では (False, "V7/V")、Fm では (True, None)
    """
    if chord == "N" or key_root not in NOTES:
        return False, None

    root, quality, _ = parse_chord_symbol(chord)
    if root not in NOTES:
        return False, None

    key_idx = NOTES.index(key_root)
    semi = (NOTES.index(root) - key_idx) % 12

    # ダイアトニック判定 (長短調の標準ダイアトニック集合、vii°/viiø7/V7等を含む)
    if mode == "minor":
        diatonic_pairs = {
            (0, "m"), (0, "m7"),
            (2, "dim"), (2, "m7b5"),
            (3, ""), (3, "maj7"),
            (5, "m"), (5, "m7"),
            (7, "m"), (7, "m7"), (7, ""), (7, "7"),  # harmonic minor V / V7
            (8, ""), (8, "maj7"),
            (10, ""), (10, "7"),
            (11, "dim"), (11, "dim7"),  # harmonic minor vii°
        }
        diatonic_target_semis = {0: "i", 3: "bIII", 5: "iv", 7: "v", 8: "bVI", 10: "bVII"}
    else:
        diatonic_pairs = {
            (0, ""), (0, "maj7"), (0, "sus4"), (0, "sus2"),
            (2, "m"), (2, "m7"),
            (4, "m"), (4, "m7"),
            (5, ""), (5, "maj7"),
            (7, ""), (7, "7"), (7, "sus4"),
            (9, "m"), (9, "m7"),
            (11, "dim"), (11, "m7b5"),
        }
        diatonic_target_semis = {0: "I", 2: "ii", 4: "iii", 5: "IV", 7: "V", 9: "vi"}

    if (semi, quality) in diatonic_pairs:
        return False, None

    # セカンダリードミナント / 副導音和音の判定
    sec_func: str | None = None
    next_semi: int | None = None
    if next_chord and next_chord != "N":
        n_root, _, _ = parse_chord_symbol(next_chord)
        if n_root in NOTES:
            next_semi = (NOTES.index(n_root) - key_idx) % 12

    # ドミナント / メジャー型: 5度下 (target = (semi + 5) % 12) への進行
    if quality in ("7", ""):
        target_semi = (semi + 5) % 12
        if target_semi in diatonic_target_semis and target_semi != 0:
            # 7th付き、または次拍が実際に解決先（または偽終止先）ならセカンダリードミナント認定
            if quality == "7" or next_semi == target_semi:
                label = "V7" if quality == "7" else "V"
                sec_func = f"{label}/{diatonic_target_semis[target_semi]}"
    # 副導音和音: 半音上 (target = (semi + 1) % 12) への解決
    elif quality in ("dim", "dim7", "m7b5"):
        target_semi = (semi + 1) % 12
        if target_semi in diatonic_target_semis and target_semi != 0:
            if next_semi == target_semi or quality == "dim7":
                lbl = "vii°7" if quality == "dim7" else ("viiø7" if quality == "m7b5" else "vii°")
                sec_func = f"{lbl}/{diatonic_target_semis[target_semi]}"

    # セカンダリードミナントはトニサイゼーション由来、それ以外の非ダイアトニックは借用/モーダルインターチェンジ
    is_borrowed = sec_func is None
    return is_borrowed, sec_func


def _sharpen_chroma_matrix(chroma: np.ndarray, floor_scale: float = 0.85) -> np.ndarray:
    """
    実音源の倍音・残響由来の広帯域ペデスタル（40パーセンタイル床）を除去して L2 正規化する。
    クリーンな合成和音（12音中7音以上が0）では床=0となるため無劣化で通過する。
    """
    c = np.maximum(np.asarray(chroma, dtype=np.float64), 0.0)
    if c.size == 0:
        return c
    floor = np.percentile(c, 40, axis=0, keepdims=True)
    cleaned = np.maximum(0.0, c - floor_scale * floor)
    # 完全にフラットな入力で全ゼロになった場合は元ベクトルへフォールバック
    c_norms = np.linalg.norm(cleaned, axis=0, keepdims=True)
    orig_norms = np.linalg.norm(c, axis=0, keepdims=True)
    use_cleaned = c_norms > 1e-9
    out = np.where(use_cleaned, cleaned / np.where(use_cleaned, c_norms, 1.0), 0.0)
    out = np.where(
        (~use_cleaned) & (orig_norms > 1e-9),
        c / np.where(orig_norms > 1e-9, orig_norms, 1.0),
        out,
    )
    return out


def detect_tensions(
    chroma_vec: np.ndarray,
    chord: str,
    rel_thresh: float = 0.52,
    abs_thresh: float = 0.28,
    max_tensions: int = 2,
) -> list[str]:
    """
    確定したコア和音に対する床除去済み残差クロマからテンション (9, b9, #9, add9, 11, #11, 13, b13, 6) を抽出する。
    """
    root, quality, _ = parse_chord_symbol(chord)
    if not root or quality == "N" or root not in NOTES:
        return []
    raw = np.maximum(np.asarray(chroma_vec, dtype=np.float64), 0.0)
    if float(np.linalg.norm(raw)) < 1e-9:
        return []

    c = _sharpen_chroma_matrix(raw.reshape(12, 1))[:, 0]
    root_idx = NOTES.index(root)
    core_intervals = QUALITY_INTERVALS.get(quality, (0, 4, 7))
    core_pcs = {(root_idx + iv) % 12 for iv in core_intervals}
    core_energies = [float(c[pc]) for pc in core_pcs]
    mean_core = float(np.mean(core_energies)) if core_energies else 0.0
    if mean_core < 1e-6:
        return []

    has_7th = quality in SEVENTH_QUALITIES
    candidates: list[tuple[float, str]] = []

    # インターバルごとのテンション候補（和音品質との整合性を考慮）
    tension_rules: list[tuple[int, str, bool]] = [
        (2, "9" if has_7th else "add9", quality != "sus2"),
        (1, "b9", quality in ("7", "dim", "dim7")),
        (3, "#9", quality in ("7", "")),
        (5, "11", quality != "sus4"),
        (6, "#11", quality not in ("dim", "dim7", "m7b5")),
        (9, "13" if has_7th else "6", quality != "dim7"),
        (8, "b13", quality == "7"),
    ]

    for iv, label, allowed in tension_rules:
        if not allowed:
            continue
        pc = (root_idx + iv) % 12
        if pc in core_pcs:
            continue
        val = float(c[pc])
        if val >= abs_thresh and val >= rel_thresh * mean_core:
            candidates.append((val, label))

    candidates.sort(key=lambda x: x[0], reverse=True)
    return [lbl for _, lbl in candidates[:max_tensions]]


def format_chord_full(
    chord: str,
    tensions: list[str],
    bass_note: str | None = None,
) -> str:
    """コア和音・テンション・ベース音から可読なフルコード表記 (例: 'Cmaj7(9)/E') を組み立てる。"""
    if chord == "N" or not chord:
        return "N"
    root, quality, _ = parse_chord_symbol(chord)
    out = f"{root}{quality}"
    if tensions:
        out = f"{out}({','.join(tensions)})"
    if bass_note and bass_note in NOTES and bass_note != root:
        out = f"{out}/{bass_note}"
    return out


def classify_inversion(chord: str, bass_note: str | None) -> str:
    """コード構成音に対するベース音の位置から展開形を分類する。"""
    if not bass_note or chord == "N":
        return "root"
    root, quality, _ = parse_chord_symbol(chord)
    if root not in NOTES or bass_note not in NOTES:
        return "root"
    if bass_note == root:
        return "root"
    iv = (NOTES.index(bass_note) - NOTES.index(root)) % 12
    intervals = QUALITY_INTERVALS.get(quality, (0, 4, 7))
    if iv in intervals:
        pos = intervals.index(iv)
        return {1: "1st", 2: "2nd", 3: "3rd"}.get(pos, "non_chord_bass")
    return "non_chord_bass"


def viterbi_decode_chords(
    beat_chroma: np.ndarray,
    self_prob: float = 0.42,
    emission_temp: float = 20.0,
    extended: bool = False,
    no_chord_energy_thresh: float = 1e-4,
    no_chord_sim_thresh: float = 0.45,
) -> tuple[list[str], list[float]]:
    """
    ビート同期クロマ (12 x B) から HMM/Viterbi でコード列と信頼度を推定する。

    Args:
        beat_chroma: (12, B) のクロマ行列
        self_prob: 自己遷移確率
        emission_temp: 放射スコア温度係数
        extended: True で v2.2 拡張 133 状態、False で後方互換 24 三和音状態
    """
    if beat_chroma.ndim != 2 or beat_chroma.shape[0] != 12 or beat_chroma.shape[1] == 0:
        return [], []

    n_beats = beat_chroma.shape[1]
    norms = np.linalg.norm(beat_chroma, axis=0, keepdims=True)
    safe_chroma = np.where(norms > 1e-9, beat_chroma / np.where(norms > 1e-9, norms, 1.0), 0.0)

    if extended:
        names = EXTENDED_CHORD_NAMES
        templates = EXTENDED_CHORD_TEMPLATES
        n_states = len(names)
        sharp_chroma = _sharpen_chroma_matrix(beat_chroma)
        sim = np.clip(templates @ sharp_chroma, 0.0, 1.0)
        # 無音・低類似度フレームでは最終状態 "N" が選ばれるようスコア調整
        max_chord_sim = np.max(sim[:-1, :], axis=0)
        low_energy = (norms[0] < no_chord_energy_thresh) | (max_chord_sim < no_chord_sim_thresh)
        sim[-1, :] = np.where(low_energy, 0.95, 0.0)

        scored = sim + EXTENDED_PARSIMONY_BONUS[:, np.newaxis]
        log_emit = emission_temp * scored
        log_trans = (
            EXTENDED_TRANSITION_LOG_MAT
            if abs(self_prob - 0.42) < 1e-9
            else _build_extended_transition_log_matrix(self_prob=self_prob)
        )
    else:
        names = CHORD_NAMES
        templates = CHORD_TEMPLATES
        n_states = len(names)
        sim = np.clip(templates @ safe_chroma, 0.0, 1.0)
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
        scores = dp[:, t - 1 : t] + log_trans
        best_prev = np.argmax(scores, axis=0)
        dp[:, t] = scores[best_prev, np.arange(n_states)] + log_emit[:, t]
        backptr[:, t] = best_prev

    path = np.zeros(n_beats, dtype=np.int32)
    path[-1] = int(np.argmax(dp[:, -1]))
    for t in range(n_beats - 2, -1, -1):
        path[t] = backptr[path[t + 1], t + 1]

    chords = [names[idx] for idx in path]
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

    key_labels: list[tuple[str, str]] = []
    key_mats: list[np.ndarray] = []
    for mode in ("major", "minor"):
        prof = np.array(KEY_PROFILES[mode], dtype=np.float64)
        prof /= np.linalg.norm(prof) + 1e-12
        for shift in range(12):
            key_labels.append((NOTES[shift], mode))
            key_mats.append(np.roll(prof, shift))
    key_mat = np.stack(key_mats, axis=0)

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

    if n_beats <= min_segment_beats:
        vals, counts = np.unique([f"{k}:{m}" for k, m in raw_keys], return_counts=True)
        top = str(vals[int(np.argmax(counts))]).split(":")
        return [(top[0], top[1])] * n_beats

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


def _normalize_beat_frames(
    n_frames: int,
    beat_frames: np.ndarray,
    sr: int,
    hop_length: int,
) -> np.ndarray:
    valid_beats = np.asarray(beat_frames, dtype=np.int32)
    valid_beats = valid_beats[(valid_beats >= 0) & (valid_beats < n_frames)]
    valid_beats = np.unique(valid_beats)
    if len(valid_beats) < 2:
        step = max(1, int(round(0.5 * sr / hop_length)))
        valid_beats = np.arange(0, n_frames, step, dtype=np.int32)
    return valid_beats


def _build_subbeat_frames(valid_beats: np.ndarray, n_frames: int) -> np.ndarray:
    """各ビート間の中点フレームを挿入し、2倍密度（半拍）のフレーム配列を生成する。"""
    if len(valid_beats) == 0:
        return np.zeros(0, dtype=np.int32)
    sub: list[int] = []
    for i in range(len(valid_beats)):
        b0 = int(valid_beats[i])
        sub.append(b0)
        if i + 1 < len(valid_beats):
            b1 = int(valid_beats[i + 1])
            mid = (b0 + b1) // 2
            if mid > b0:
                sub.append(mid)
        else:
            step = int(valid_beats[-1] - valid_beats[-2]) if len(valid_beats) >= 2 else 1
            mid = min(n_frames - 1, b0 + max(1, step // 2))
            if mid > b0:
                sub.append(mid)
    return np.unique(np.asarray(sub, dtype=np.int32))


def _sync_matrix_to_frames(
    mat: np.ndarray,
    frames: np.ndarray,
) -> np.ndarray:
    """任意 (D, T) 行列を指定フレーム境界へ median 集約し、(D, len(frames)) へ揃える。"""
    synced = librosa.util.sync(mat, frames, aggregate=np.median)
    n_cols = synced.shape[1]
    if n_cols == len(frames) + 1:
        synced = synced[:, 1:]
    return np.asarray(synced[:, : len(frames)], dtype=np.float64)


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

    valid_beats = _normalize_beat_frames(n_frames, beat_frames, sr, hop_length)
    beat_chroma = _sync_matrix_to_frames(chroma_cqt, valid_beats)
    n_cols = beat_chroma.shape[1]
    frames_used = valid_beats[:n_cols]
    beat_times = [
        round(float(librosa.frames_to_time(int(f), sr=sr, hop_length=hop_length)), 4)
        for f in frames_used
    ]
    return beat_chroma, beat_times


def estimate_beat_bass(
    n_beats: int,
    valid_beats: np.ndarray,
    bass_chroma: np.ndarray | None = None,
    bass_f0_hz: np.ndarray | list[float] | None = None,
) -> tuple[list[str | None], list[float]]:
    """
    Demucs bass ステムのクロマまたは F0 列から各拍のベース音名と信頼度を推定する。
    """
    if n_beats == 0:
        return [], []

    if bass_chroma is not None and bass_chroma.ndim == 2 and bass_chroma.shape[0] == 12 and bass_chroma.shape[1] > 0:
        bc = _sync_matrix_to_frames(bass_chroma, valid_beats)
        notes_out: list[str | None] = []
        confs_out: list[float] = []
        for i in range(n_beats):
            if i >= bc.shape[1]:
                notes_out.append(None)
                confs_out.append(0.0)
                continue
            col = np.maximum(bc[:, i], 0.0)
            norm = float(np.linalg.norm(col))
            if norm < 1e-6:
                notes_out.append(None)
                confs_out.append(0.0)
                continue
            best_pc = int(np.argmax(col))
            conf = float(col[best_pc] / norm)
            notes_out.append(NOTES[best_pc])
            confs_out.append(round(conf, 4))
        return notes_out, confs_out

    if bass_f0_hz is not None:
        arr = np.asarray(bass_f0_hz, dtype=np.float64)
        if len(arr) > 0:
            notes_out = []
            confs_out = []
            edges = np.append(valid_beats[:n_beats], len(arr))
            for i in range(n_beats):
                s = min(int(edges[i]), len(arr) - 1)
                e = max(s + 1, min(int(edges[i + 1]), len(arr)))
                seg = arr[s:e]
                voiced = seg[np.isfinite(seg) & (seg >= 25.0) & (seg <= 400.0)]
                if len(voiced) == 0:
                    notes_out.append(None)
                    confs_out.append(0.0)
                    continue
                med_hz = float(np.median(voiced))
                midi = int(round(69.0 + 12.0 * math.log2(med_hz / 440.0)))
                voiced_ratio = float(len(voiced) / max(1, len(seg)))
                notes_out.append(NOTES[midi % 12])
                confs_out.append(round(voiced_ratio, 4))
            return notes_out, confs_out

    return [None] * n_beats, [0.0] * n_beats


def extract_voicing_register(
    cqt_mag: np.ndarray,
    valid_beats: np.ndarray,
    fmin_midi: float = 24.0,
) -> list[dict[str, Any]]:
    """
    多オクターブ CQT 振幅スペクトログラム (例: 84 bins = C1..B7, 12 bins/oct) を
    ビート同期し、各拍のボイシング音域・広がり統計を算出する。
    """
    if cqt_mag.ndim != 2 or cqt_mag.shape[0] < 24 or cqt_mag.shape[1] == 0:
        return []

    beat_cqt = np.maximum(_sync_matrix_to_frames(cqt_mag, valid_beats), 0.0)
    n_bins, n_beats = beat_cqt.shape
    midi_grid = fmin_midi + np.arange(n_bins, dtype=np.float64)

    # 3レジスター境界: Low (0..23: C1-B2), Mid (24..47: C3-B4), High (48..: C5+)
    low_end = min(24, n_bins)
    mid_end = min(48, n_bins)
    n_octaves = max(1, n_bins // 12)

    out: list[dict[str, Any]] = []
    for t in range(n_beats):
        col = beat_cqt[:, t]
        power = col * col
        total = float(np.sum(power))
        if total <= 1e-12:
            out.append(
                {
                    "register_energy": [0.0, 0.0, 0.0],
                    "pitch_centroid_midi": 0.0,
                    "voicing_spread_semitones": 0.0,
                    "active_octaves": 0,
                }
            )
            continue

        e_low = float(np.sum(power[:low_end]) / total)
        e_mid = float(np.sum(power[low_end:mid_end]) / total)
        e_high = float(np.sum(power[mid_end:]) / total)

        centroid = float(np.sum(midi_grid * power) / total)
        spread = float(math.sqrt(max(0.0, float(np.sum(((midi_grid - centroid) ** 2) * power) / total))))

        active_oct = 0
        for oct_i in range(n_octaves):
            s = oct_i * 12
            e = min(n_bins, s + 12)
            if float(np.sum(power[s:e]) / total) >= 0.10:
                active_oct += 1

        out.append(
            {
                "register_energy": [round(e_low, 4), round(e_mid, 4), round(e_high, 4)],
                "pitch_centroid_midi": round(centroid, 2),
                "voicing_spread_semitones": round(spread, 2),
                "active_octaves": active_oct,
            }
        )
    return out


def extract_passing_chords(
    chroma_cqt: np.ndarray,
    beat_frames: np.ndarray,
    beat_chords: list[dict[str, Any]],
    sr: int,
    hop_length: int = 512,
    bass_chroma: np.ndarray | None = None,
    bass_f0_hz: np.ndarray | list[float] | None = None,
    extended: bool = True,
    self_prob: float = 0.30,
) -> list[dict[str, Any]]:
    """
    半拍（8分音符）分解能のコード推定を行い、拍頭コードと異なる裏拍の経過和音・経過ベースを抽出する。
    """
    n_frames = chroma_cqt.shape[1]
    if n_frames == 0 or len(beat_chords) < 2:
        return []

    valid_beats = _normalize_beat_frames(n_frames, beat_frames, sr, hop_length)
    sub_frames = _build_subbeat_frames(valid_beats, n_frames)
    if len(sub_frames) <= len(valid_beats):
        return []

    sub_chroma = _sync_matrix_to_frames(chroma_cqt, sub_frames)
    sub_chords, sub_confs = viterbi_decode_chords(
        sub_chroma, self_prob=self_prob, extended=extended
    )
    sub_bass, sub_bass_confs = estimate_beat_bass(
        len(sub_chords), sub_frames, bass_chroma=bass_chroma, bass_f0_hz=bass_f0_hz
    )

    beat_set = set(int(f) for f in valid_beats)
    # フレーム -> 直前の拍インデックス
    passing: list[dict[str, Any]] = []
    beat_idx = -1
    for idx, f in enumerate(sub_frames[: len(sub_chords)]):
        fi = int(f)
        if fi in beat_set:
            beat_idx += 1
            continue
        if beat_idx < 0 or beat_idx >= len(beat_chords):
            continue

        parent = beat_chords[beat_idx]
        c_sub = sub_chords[idx]
        conf_sub = sub_confs[idx]
        b_note = sub_bass[idx] if sub_bass_confs[idx] >= 0.45 else None
        tensions = detect_tensions(sub_chroma[:, idx], c_sub) if extended else []
        full_sub = format_chord_full(c_sub, tensions, b_note)

        parent_full = str(parent.get("chord_full", parent["chord"]))
        parent_chord = str(parent["chord"])
        parent_bass = parent.get("bass_note")

        # 拍頭コードと和音または分数ベースが異なる場合のみ経過和音イベントとして記録
        if (c_sub != parent_chord or (b_note is not None and b_note != parent_bass)) and c_sub != "N":
            k_str = str(parent.get("local_key", "C:maj"))
            k_root, k_mode_short = k_str.split(":") if ":" in k_str else ("C", "maj")
            k_mode = "minor" if k_mode_short == "min" else "major"
            t_sec = round(float(librosa.frames_to_time(fi, sr=sr, hop_length=hop_length)), 4)
            passing.append(
                {
                    "beat_pos": round(beat_idx + 0.5, 2),
                    "time_sec": t_sec,
                    "chord": c_sub,
                    "chord_full": full_sub,
                    "bass_note": b_note,
                    "tensions": tensions,
                    "roman": chord_to_roman(c_sub, k_root, k_mode),
                    "conf": conf_sub,
                    "from_chord": parent_full,
                }
            )
    return passing


def extract_beat_chord_sequence(
    chroma_cqt: np.ndarray,
    beat_frames: np.ndarray,
    sr: int,
    hop_length: int = 512,
    self_prob: float = 0.42,
    window_beats: int = 16,
    min_key_beats: int = 8,
    short_window_beats: int = 4,
    short_min_key_beats: int = 3,
    extended: bool = True,
    bass_chroma: np.ndarray | None = None,
    bass_f0_hz: np.ndarray | list[float] | None = None,
    cqt_mag: np.ndarray | None = None,
    bass_conf_thresh: float = 0.45,
) -> tuple[list[dict[str, Any]], np.ndarray]:
    """
    ビート同期コード列 (v2.2 拡張フィールド込み) とビート同期クロマ (12 x B) を一括生成する。
    """
    n_frames = chroma_cqt.shape[1]
    if n_frames == 0:
        return [], np.zeros((12, 0), dtype=np.float64)

    valid_beats = _normalize_beat_frames(n_frames, beat_frames, sr, hop_length)
    beat_chroma, beat_times = sync_chroma_to_beats(
        chroma_cqt=chroma_cqt,
        beat_frames=valid_beats,
        sr=sr,
        hop_length=hop_length,
    )
    n_beats = beat_chroma.shape[1]
    if n_beats == 0:
        return [], beat_chroma

    chords, confs = viterbi_decode_chords(
        beat_chroma, self_prob=self_prob, extended=extended
    )
    local_keys = estimate_local_keys(
        beat_chroma,
        window_beats=window_beats,
        min_segment_beats=min_key_beats,
    )
    short_keys = estimate_local_keys(
        beat_chroma,
        window_beats=short_window_beats,
        min_segment_beats=short_min_key_beats,
    )
    bass_notes, bass_confs = estimate_beat_bass(
        n_beats, valid_beats[:n_beats], bass_chroma=bass_chroma, bass_f0_hz=bass_f0_hz
    )
    voicing_list = (
        extract_voicing_register(cqt_mag, valid_beats[:n_beats])
        if cqt_mag is not None
        else []
    )

    beat_chords: list[dict[str, Any]] = []
    for i in range(n_beats):
        t_sec = beat_times[i]
        chord = chords[i]
        conf = confs[i]
        k_root, k_mode = local_keys[i]
        sk_root, sk_mode = short_keys[i]
        mode_short = "maj" if k_mode == "major" else "min"
        short_mode_short = "maj" if sk_mode == "major" else "min"

        root, quality, _ = parse_chord_symbol(chord)
        tensions = detect_tensions(beat_chroma[:, i], chord) if extended else []

        b_note = bass_notes[i] if bass_confs[i] >= bass_conf_thresh else None
        is_slash = bool(b_note and root and b_note != root and chord != "N")
        slash_chord = f"{chord}/{b_note}" if is_slash else chord
        chord_full = format_chord_full(chord, tensions, b_note if is_slash else None)
        inversion = classify_inversion(chord, b_note) if b_note else "root"

        next_chord = chords[i + 1] if i + 1 < n_beats else None
        is_borrowed, sec_func = classify_chord_function(chord, k_root, k_mode, next_chord=next_chord)
        is_tonicization = (sk_root, sk_mode) != (k_root, k_mode)

        entry: dict[str, Any] = {
            "beat": i,
            "time_sec": t_sec,
            "chord": chord,
            "quality": quality if chord != "N" else "N",
            "tensions": tensions,
            "bass_note": b_note,
            "bass_conf": bass_confs[i],
            "is_slash": is_slash,
            "slash_chord": slash_chord,
            "chord_full": chord_full,
            "inversion": inversion,
            "roman": chord_to_roman(chord, k_root, k_mode),
            "secondary_function": sec_func,
            "is_borrowed": is_borrowed,
            "local_key": f"{k_root}:{mode_short}",
            "short_key": f"{sk_root}:{short_mode_short}",
            "is_tonicization": is_tonicization,
            "conf": conf,
        }
        if i < len(voicing_list):
            entry["voicing"] = voicing_list[i]
        beat_chords.append(entry)

    return beat_chords, beat_chroma
