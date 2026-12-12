"""
test_harmonics_h3.py
====================
H3 (メロ・サビ境界検出 & Demucs ステム連動ソロ区間検出) の単体テスト。
"""

import numpy as np

from analyzer.harmonics_chords import CHORD_INDEX, CHORD_TEMPLATES
from analyzer.harmonics_structure import detect_solo_sections, segment_beat_structure


def test_segment_beat_structure_detects_verse_and_chorus():
    # Intro(16) -> Verse(16) -> Chorus(16) -> Verse(16) -> Chorus(16)
    c_intro = np.tile(CHORD_TEMPLATES[CHORD_INDEX["C"]][:, None], (1, 16))
    c_verse = np.tile(CHORD_TEMPLATES[CHORD_INDEX["Am"]][:, None], (1, 16))
    c_chorus = np.tile(CHORD_TEMPLATES[CHORD_INDEX["F"]][:, None], (1, 16))
    chroma = np.hstack([c_intro, c_verse, c_chorus, c_verse, c_chorus])

    rms = np.concatenate([
        np.full(16, 0.3),
        np.full(16, 0.5),
        np.full(16, 1.0),
        np.full(16, 0.5),
        np.full(16, 1.0),
    ])
    vocal_rms = np.concatenate([
        np.full(16, 0.01),  # intro
        np.full(16, 0.7),   # verse
        np.full(16, 0.9),   # chorus
        np.full(16, 0.7),   # verse
        np.full(16, 0.9),   # chorus
    ])
    beat_times = [i * 0.5 for i in range(80)]

    sections = segment_beat_structure(
        beat_chroma=chroma,
        beat_rms=rms,
        beat_times=beat_times,
        vocal_beat_rms=vocal_rms,
        min_section_beats=8,
    )
    labels = [s["label"] for s in sections]
    assert len(sections) >= 3
    assert "chorus" in labels
    assert "intro" in labels


def test_detect_solo_sections_identifies_guitar_solo():
    n_beats = 64
    beat_times = [i * 0.5 for i in range(n_beats)]
    # 0..16 歌, 16..32 ギターソロ(ボーカル無音), 32..64 歌
    vocal_rms = np.full(n_beats, 0.8)
    vocal_rms[16:32] = 0.02

    other_rms = np.full(n_beats, 0.4)
    other_rms[16:32] = 0.95  # ソロで突出
    bass_rms = np.full(n_beats, 0.4)

    solos = detect_solo_sections(
        beat_times=beat_times,
        vocal_beat_rms=vocal_rms,
        stem_beat_rms={"other": other_rms, "bass": bass_rms},
        min_solo_beats=8,
        prominence_ratio=1.2,
    )
    assert len(solos) == 1
    assert solos[0]["start_beat"] == 16
    assert solos[0]["end_beat"] == 32
    assert solos[0]["lead_stem"] == "other"
    assert solos[0]["prominence"] > 2.0
