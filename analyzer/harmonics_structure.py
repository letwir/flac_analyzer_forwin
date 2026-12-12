"""
analyzer/harmonics_structure.py
===============================
H3: ビート同期 SSM によるメロ・サビ切り替わりタイミング（セクション境界・ラベル）検出、
および Demucs ステム連動によるソロパート区間検出モジュール。
"""

from __future__ import annotations

from typing import Any

import numpy as np
from scipy.signal import find_peaks

from .structure_ssm import compute_novelty_curve, compute_ssm


def segment_beat_structure(
    beat_chroma: np.ndarray,
    beat_rms: np.ndarray,
    beat_times: list[float],
    vocal_beat_rms: np.ndarray | None = None,
    min_section_beats: int = 8,
) -> list[dict[str, Any]]:
    """
    ビート同期クロマ (12 x B) とビート同期 RMS (B,) から SSM/Novelty を計算し、
    intro / verse / chorus / outro / instrumental のセクション一覧を返す。
    """
    n_beats = beat_chroma.shape[1] if beat_chroma.ndim == 2 else 0
    if n_beats == 0 or len(beat_times) == 0:
        return []

    rms = np.asarray(beat_rms, dtype=np.float64)[:n_beats]
    if len(rms) < n_beats:
        rms = np.pad(rms, (0, n_beats - len(rms)), mode="edge")
    rms_norm = rms / (np.max(rms) + 1e-9)

    feat = np.vstack([beat_chroma, rms_norm[np.newaxis, :] * 2.0])
    ssm = compute_ssm(feat)
    k_size = min(16, max(4, (n_beats // 4) * 2))
    novelty = compute_novelty_curve(ssm, kernel_size=k_size)

    peaks, _ = find_peaks(novelty, distance=max(4, min_section_beats), prominence=0.12)
    boundaries = [0] + [int(p) for p in peaks if min_section_beats <= int(p) <= n_beats - min_section_beats] + [n_beats]
    boundaries = sorted(set(boundaries))

    # 区間ごとの特徴ベクトルとエネルギーを集計
    seg_vecs: list[np.ndarray] = []
    seg_energies: list[float] = []
    seg_vocal_ratios: list[float] = []

    v_rms = None
    v_thresh = 0.0
    if vocal_beat_rms is not None and len(vocal_beat_rms) >= n_beats:
        v_rms = np.asarray(vocal_beat_rms[:n_beats], dtype=np.float64)
        v_p90 = float(np.percentile(v_rms, 90))
        v_thresh = v_p90 * 0.25 if v_p90 > 1e-6 else 1e9

    for i in range(len(boundaries) - 1):
        s, e = boundaries[i], boundaries[i + 1]
        vec = np.mean(beat_chroma[:, s:e], axis=1)
        vec /= np.linalg.norm(vec) + 1e-9
        seg_vecs.append(vec)
        seg_energies.append(float(np.mean(rms_norm[s:e])))
        if v_rms is not None:
            seg_vocal_ratios.append(float(np.mean(v_rms[s:e] > v_thresh)))
        else:
            seg_vocal_ratios.append(1.0)

    n_segs = len(seg_vecs)
    # 区間間の類似度から反復回数をカウント
    repeat_counts = [0] * n_segs
    for i in range(n_segs):
        for j in range(n_segs):
            if i != j and float(np.dot(seg_vecs[i], seg_vecs[j])) > 0.85:
                repeat_counts[i] += 1

    # Chorus スコア = エネルギー + 反復ボーナス (ボーカルあり区間を優先)
    chorus_scores = [
        seg_energies[i] + 0.25 * repeat_counts[i] + (0.2 if seg_vocal_ratios[i] >= 0.3 else -0.3)
        for i in range(n_segs)
    ]
    max_c_score = max(chorus_scores) if chorus_scores else 0.0

    sections: list[dict[str, Any]] = []
    for i in range(n_segs):
        s, e = boundaries[i], boundaries[i + 1]
        has_vocal = seg_vocal_ratios[i] >= 0.3

        if i == 0 and not has_vocal and n_segs > 2:
            label = "intro"
        elif i == n_segs - 1 and not has_vocal and n_segs > 2:
            label = "outro"
        elif not has_vocal:
            label = "instrumental"
        elif chorus_scores[i] >= max_c_score - 0.12 and seg_energies[i] >= float(np.median(seg_energies)):
            label = "chorus"
        else:
            label = "verse"

        start_sec = float(beat_times[s])
        end_sec = float(beat_times[min(e - 1, len(beat_times) - 1)])
        sections.append(
            {
                "label": label,
                "start_beat": s,
                "end_beat": e,
                "start_sec": round(start_sec, 4),
                "end_sec": round(end_sec, 4),
                "energy_mean": round(seg_energies[i], 4),
            }
        )

    return sections


def detect_solo_sections(
    beat_times: list[float],
    vocal_beat_rms: np.ndarray,
    stem_beat_rms: dict[str, np.ndarray],
    min_solo_beats: int = 8,
    prominence_ratio: float = 1.15,
) -> list[dict[str, Any]]:
    """
    Demucs ステムのビート同期 RMS から、ボーカル無音の間奏かつ特定楽器ステムが
    突出しているソロパート区間を検出する。
    """
    n_beats = len(beat_times)
    if n_beats < min_solo_beats * 2 or len(vocal_beat_rms) < n_beats:
        return []

    v_rms = np.asarray(vocal_beat_rms[:n_beats], dtype=np.float64)
    v_p90 = float(np.percentile(v_rms, 90))
    if v_p90 < 1e-5:
        # インスト曲（ボーカルなし）はボーカル無音条件でのソロ検出対象外
        return []

    vocal_active = v_rms > (v_p90 * 0.25)
    active_indices = np.where(vocal_active)[0]
    if len(active_indices) < min_solo_beats:
        return []

    # 最初のボーカル開始〜最後のボーカル終了の間を間奏探索対象（Intro/Outro除外）
    first_v = int(active_indices[0])
    last_v = int(active_indices[-1])
    if last_v - first_v < min_solo_beats:
        return []

    # ボーカル無音の連続区間を抽出
    silent_runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for t in range(first_v, last_v + 1):
        if not vocal_active[t]:
            if run_start is None:
                run_start = t
        else:
            if run_start is not None:
                if t - run_start >= min_solo_beats:
                    silent_runs.append((run_start, t))
                run_start = None
    if run_start is not None and (last_v + 1 - run_start) >= min_solo_beats:
        silent_runs.append((run_start, last_v + 1))

    if not silent_runs or not stem_beat_rms:
        return []

    # 歌中（vocal_active）の各楽器ステム平均エネルギーを基準値とする
    solos: list[dict[str, Any]] = []
    for s, e in silent_runs:
        best_stem = ""
        best_prom = 0.0
        for stem_name, s_rms_raw in stem_beat_rms.items():
            if stem_name == "vocals" or len(s_rms_raw) < n_beats:
                continue
            s_rms = np.asarray(s_rms_raw[:n_beats], dtype=np.float64)
            base_energy = float(np.mean(s_rms[vocal_active])) + 1e-9
            seg_energy = float(np.mean(s_rms[s:e]))
            prom = seg_energy / base_energy
            if prom > best_prom:
                best_prom = prom
                best_stem = stem_name

        if best_stem and best_prom >= prominence_ratio:
            solos.append(
                {
                    "start_beat": s,
                    "end_beat": e,
                    "start_sec": round(float(beat_times[s]), 4),
                    "end_sec": round(float(beat_times[min(e - 1, n_beats - 1)]), 4),
                    "lead_stem": best_stem,
                    "prominence": round(best_prom, 4),
                }
            )

    return solos


def enrich_sections_with_harmonics(
    sections: list[dict[str, Any]],
    beat_chords: list[dict[str, Any]],
    passing_chords: list[dict[str, Any]] | None = None,
    max_preview_chords: int = 16,
) -> list[dict[str, Any]]:
    """
    各セクションへ和声・ボイシング・コード進行プレビュー要約を付与し、
    LLM がセクション単位で楽曲展開を「聴く」ように把握できる構造にする。
    """
    from collections import Counter
    from .harmonics_chords import SEVENTH_QUALITIES

    if not sections or not beat_chords:
        return sections

    n_beats = len(beat_chords)
    passing_list = passing_chords or []

    for sec in sections:
        s = max(0, int(sec.get("start_beat", 0)))
        e = min(n_beats, int(sec.get("end_beat", n_beats)))
        if e <= s:
            continue
        seg = beat_chords[s:e]
        seg_len = len(seg)

        keys = [str(b.get("local_key", "C:maj")) for b in seg]
        dom_key = Counter(keys).most_common(1)[0][0]

        surprises = [float(b.get("surprise_idyom", 0.0)) for b in seg]
        tensions = [float(b.get("tonal_tension", 0.0)) for b in seg]
        seventh_cnt = sum(1 for b in seg if str(b.get("quality", "")) in SEVENTH_QUALITIES)
        slash_cnt = sum(1 for b in seg if bool(b.get("is_slash")))
        sec_dom_cnt = sum(1 for b in seg if bool(b.get("secondary_function")))
        pass_cnt = sum(
            1 for p in passing_list if s <= float(p.get("beat_pos", -1.0)) < e
        )

        # 連続重複を除いたコード進行プレビュー (chord_full 優先)
        preview: list[str] = []
        for b in seg:
            cf = str(b.get("chord_full", b.get("chord", "")))
            if not cf:
                continue
            if not preview or preview[-1] != cf:
                preview.append(cf)
                if len(preview) >= max_preview_chords:
                    break

        sec["dominant_key"] = dom_key
        sec["mean_surprise"] = round(float(np.mean(surprises)), 4)
        sec["mean_tension"] = round(float(np.mean(tensions)), 4)
        sec["seventh_chord_rate"] = round(seventh_cnt / seg_len, 4)
        sec["slash_chord_rate"] = round(slash_cnt / seg_len, 4)
        sec["secondary_dominant_rate"] = round(sec_dom_cnt / seg_len, 4)
        sec["passing_chord_count"] = pass_cnt
        sec["chord_progression_preview"] = preview

        voicings = [
            b["voicing"]
            for b in seg
            if isinstance(b.get("voicing"), dict)
            and float(b["voicing"].get("pitch_centroid_midi", 0.0)) > 0.0
        ]
        if voicings:
            sec["voicing_spread_mean"] = round(
                float(np.mean([v["voicing_spread_semitones"] for v in voicings])), 4
            )
            sec["pitch_centroid_midi_mean"] = round(
                float(np.mean([v["pitch_centroid_midi"] for v in voicings])), 2
            )

    return sections
