"""
test_harmonics_h4.py
====================
H4 (Melodic IC & Voice Leading 代理指標) の単体テスト。
"""

import numpy as np

from analyzer.harmonics_melody import (
    compute_melodic_ic,
    compute_voice_leading_proxy,
    extract_discrete_notes,
)


def _midi_to_hz(midi_notes: list[int], frames_per_note: int = 5) -> np.ndarray:
    arr = []
    for m in midi_notes:
        hz = 440.0 * (2.0 ** ((m - 69) / 12.0))
        arr.extend([hz] * frames_per_note)
    return np.array(arr, dtype=np.float64)


def test_melodic_ic_repetitive_vs_erratic():
    # 反復する単純な旋律 (C4-D4-E4-D4 x 4)
    simple_f0 = _midi_to_hz([60, 62, 64, 62] * 4, frames_per_note=5)
    # 予測不能な跳躍旋律
    wild_f0 = _midi_to_hz([60, 71, 58, 70, 63, 75, 59, 68, 55, 72, 61, 74, 57, 69, 64, 76], frames_per_note=5)

    ic_simple = compute_melodic_ic(simple_f0)
    ic_wild = compute_melodic_ic(wild_f0)

    assert ic_simple is not None and ic_wild is not None
    assert ic_simple < ic_wild


def test_melodic_ic_returns_none_for_instrumental():
    zeros = np.zeros(100, dtype=np.float64)
    assert compute_melodic_ic(zeros) is None
    assert extract_discrete_notes(zeros) == []


def test_voice_leading_proxy_contrary_higher_than_parallel():
    # 反行: vocal 上昇 (60->64->67->72), bass 下降 (48->45->43->40)
    v_up = _midi_to_hz([60, 64, 67, 72], frames_per_note=4)
    b_down = _midi_to_hz([48, 45, 43, 40], frames_per_note=4)
    b_up = _midi_to_hz([48, 52, 55, 60], frames_per_note=4)

    vl_contrary = compute_voice_leading_proxy(v_up, b_down)
    vl_parallel = compute_voice_leading_proxy(v_up, b_up)
    assert vl_contrary > vl_parallel
    assert vl_contrary == 1.0
    assert vl_parallel == 0.0
