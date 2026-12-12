"""
tests/test_harmonics_h1.py
==========================
H1 (ビート同期コード推定基盤 & 6D Tonnetz 時系列) の単体テスト。
"""

import numpy as np
import pytest

from analyzer.core import AudioContext, FIXED_SEQ_FRAMES
from analyzer.harmonics_chords import (
    CHORD_INDEX,
    CHORD_TEMPLATES,
    chord_to_roman,
    estimate_local_keys,
    extract_beat_chord_sequence,
    viterbi_decode_chords,
)
from analyzer.librosa_tonal import extract_tonnetz


def _make_chord_chroma(chord_seq: list[str], beats_per_chord: int = 4) -> np.ndarray:
    cols = []
    for cname in chord_seq:
        vec = CHORD_TEMPLATES[CHORD_INDEX[cname]].copy()
        for _ in range(beats_per_chord):
            cols.append(vec)
    return np.stack(cols, axis=1)


def test_chord_to_roman_major_and_minor():
    assert chord_to_roman("C", "C", "major") == "I"
    assert chord_to_roman("Dm", "C", "major") == "ii"
    assert chord_to_roman("Em", "C", "major") == "iii"
    assert chord_to_roman("F", "C", "major") == "IV"
    assert chord_to_roman("G", "C", "major") == "V"
    assert chord_to_roman("Am", "C", "major") == "vi"
    # 同主短調からの借用和音
    assert chord_to_roman("Fm", "C", "major") == "iv"
    assert chord_to_roman("G#", "C", "major") == "bVI"
    # マイナーキー
    assert chord_to_roman("Am", "A", "minor") == "i"
    assert chord_to_roman("C", "A", "minor") == "bIII"


def test_viterbi_decode_chords_suppresses_single_beat_noise():
    # C(4拍) -> G(4拍) -> Am(4拍) -> F(4拍)
    chroma = _make_chord_chroma(["C", "G", "Am", "F"], beats_per_chord=4)
    # 2拍目に弱いノイズ (F#m) を混ぜても C を維持できること
    chroma[:, 1] = 0.6 * CHORD_TEMPLATES[CHORD_INDEX["C"]] + 0.4 * CHORD_TEMPLATES[CHORD_INDEX["F#m"]]

    chords, confs = viterbi_decode_chords(chroma, self_prob=0.75)
    assert len(chords) == 16
    assert len(confs) == 16
    assert chords[0:4] == ["C", "C", "C", "C"]
    assert chords[4:8] == ["G", "G", "G", "G"]
    assert chords[8:12] == ["Am", "Am", "Am", "Am"]
    assert chords[12:16] == ["F", "F", "F", "F"]
    assert all(0.0 <= c <= 1.0 for c in confs)


def test_estimate_local_keys_detects_modulation():
    # 前半16拍: C major, 後半16拍: F# major (遠い転調)
    c_maj = _make_chord_chroma(["C", "F", "G", "C"], beats_per_chord=4)
    fs_maj = _make_chord_chroma(["F#", "B", "C#", "F#"], beats_per_chord=4)
    chroma = np.hstack([c_maj, fs_maj])

    keys = estimate_local_keys(chroma, window_beats=12, min_segment_beats=8)
    assert len(keys) == 32
    assert keys[0] == ("C", "major")
    assert keys[-1] == ("F#", "major")


def test_extract_beat_chord_sequence_schema():
    # 1拍=10フレームとして 8拍分のクロマを生成
    beat_chroma = _make_chord_chroma(["C", "Am", "F", "G"], beats_per_chord=2)
    frame_chroma = np.repeat(beat_chroma, 10, axis=1)
    beat_frames = np.arange(0, 80, 10)

    beat_chords, synced = extract_beat_chord_sequence(
        chroma_cqt=frame_chroma,
        beat_frames=beat_frames,
        sr=22050,
        hop_length=512,
    )
    assert len(beat_chords) == 8
    assert synced.shape == (12, 8)
    first = beat_chords[0]
    assert {"beat", "time_sec", "chord", "roman", "local_key", "conf"}.issubset(first)
    assert first["beat"] == 0
    assert first["chord"] == "C"


def test_extract_tonnetz_has_seq_6d():
    sr = 22050
    t = np.linspace(0, 2.0, sr * 2, endpoint=False)
    # C major chord (C4 + E4 + G4)
    y = (
        0.4 * np.sin(2 * np.pi * 261.63 * t)
        + 0.3 * np.sin(2 * np.pi * 329.63 * t)
        + 0.3 * np.sin(2 * np.pi * 392.00 * t)
    ).astype(np.float32)

    ctx = AudioContext(y=y, sr=sr, source="mix")
    feat = extract_tonnetz(ctx)
    assert len(feat.mean) == 6
    assert len(feat.seq) == FIXED_SEQ_FRAMES
    assert len(feat.seq_6d) == 6
    assert all(len(row) == FIXED_SEQ_FRAMES for row in feat.seq_6d)
