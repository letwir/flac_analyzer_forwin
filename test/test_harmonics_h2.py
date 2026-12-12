"""
test_harmonics_h2.py
====================
H2 (IDyOM Harmonic Surprise & 和声複雑度指標群) の単体テスト。
"""

import numpy as np

from analyzer.harmonics_chords import CHORD_INDEX, CHORD_TEMPLATES, chord_to_roman
from analyzer.harmonics_metrics import compute_harmonic_summary


def _make_beats(chords: list[str], key_root: str = "C", mode: str = "major") -> tuple[list[dict], np.ndarray]:
    mode_short = "maj" if mode == "major" else "min"
    beat_chords = []
    chroma_cols = []
    for i, c in enumerate(chords):
        beat_chords.append(
            {
                "beat": i,
                "time_sec": round(i * 0.5, 4),
                "chord": c,
                "roman": chord_to_roman(c, key_root, mode),
                "local_key": f"{key_root}:{mode_short}",
                "conf": 0.95,
            }
        )
        chroma_cols.append(CHORD_TEMPLATES[CHORD_INDEX[c]])
    return beat_chords, np.stack(chroma_cols, axis=1)


def test_loop_vs_random_surprise_and_loop_coverage():
    # 王道4コードループ x 4回 (32拍)
    loop_seq = ["C", "C", "G", "G", "Am", "Am", "F", "F"] * 4
    loop_beats, loop_chroma = _make_beats(loop_seq)
    loop_sum = compute_harmonic_summary(loop_beats, loop_chroma, duration_sec=16.0)

    # 予測不能な非ダイアトニック多用進行 (32拍)
    wild_seq = [
        "C", "F#", "D#m", "A", "Fm", "B", "C#m", "G",
        "G#", "Dm", "E", "A#m", "F", "B", "Gm", "C#",
    ] * 2
    wild_beats, wild_chroma = _make_beats(wild_seq)
    wild_sum = compute_harmonic_summary(wild_beats, wild_chroma, duration_sec=16.0)

    # ループ曲は Surprise が低く、Loop Coverage が高く、Modal Mixture が 0
    assert loop_sum["harmonic_surprise_idyom"] < wild_sum["harmonic_surprise_idyom"]
    assert loop_sum["harmonic_surprise_prior"] < wild_sum["harmonic_surprise_prior"]
    assert loop_sum["loop_coverage"] == 1.0
    assert loop_sum["modal_mixture_rate"] == 0.0
    assert wild_sum["modal_mixture_rate"] > 0.5
    assert loop_sum["chord_vocab_size"] == 4
    assert wild_sum["chord_vocab_size"] > 10
    # 拍別フィールドが追記されていること
    assert "surprise_idyom" in loop_beats[0]
    assert "surprise_local" in loop_beats[0]
    assert "surprise_prior" in loop_beats[0]
    assert "uncertainty" in loop_beats[0]
    assert "tonal_tension" in loop_beats[0]
    assert "tonal_momentum" in loop_beats[0]


def test_functional_harmony_and_cadence_rates():
    # C -> F -> G -> C を繰り返す（正格終止 V->I あり）
    seq = ["C", "F", "G", "C"] * 4
    beats, chroma = _make_beats(seq)
    s = compute_harmonic_summary(beats, chroma, duration_sec=8.0)

    assert s["tonic_ratio"] == 0.5
    assert s["subdominant_ratio"] == 0.25
    assert s["dominant_ratio"] == 0.25
    assert s["authentic_cadence_rate"] > 0.2
    assert s["tonal_tension_mean"] > 0.0
    assert s["tonal_momentum_mean"] > 0.0
