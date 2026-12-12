"""
test_harmonics_v2_2.py
======================
v2.2 和声表現力拡張・旧32点線形補間バグ修正・セクション要約・CPUデーモン接続の総合単体テスト。
"""

import os
import tempfile
import numpy as np

from analyzer.core import AudioContext
from analyzer.essentia_dsp import _calc_chord_sequence
from analyzer.harmonics_chords import (
    EXTENDED_CHORD_INDEX,
    EXTENDED_CHORD_TEMPLATES,
    classify_chord_function,
    detect_tensions,
    extract_beat_chord_sequence,
    extract_passing_chords,
    viterbi_decode_chords,
)
from analyzer.harmonics_metrics import compute_harmonic_summary
from analyzer.harmonics_pipeline import analyze_harmonics_payload, extract_harmonics_from_stems
from constants import NOTES
from flac_tagger import build_harmonics_tags
from worker.worker_cpu_daemon import handle_extract_harmonics


def _pc_vec(notes: list[str]) -> np.ndarray:
    v = np.zeros(12, dtype=np.float64)
    for n in notes:
        v[NOTES.index(n)] = 1.0
    return v / (np.linalg.norm(v) + 1e-12)


def test_legacy_chord_sequence_no_categorical_interpolation_hallucination():
    # A (index 0 in sorted dict) と E (index 12) のみで構成されるクロマを作成。
    # 旧実装は np.interp で中間インデックス C (index 6) 等を捏造していた。
    sr = 22050
    ctx = AudioContext(np.zeros(sr, dtype=np.float32), sr, source="mix")
    a_vec = _pc_vec(["A", "C#", "E"])
    e_vec = _pc_vec(["E", "G#", "B"])
    cols = [a_vec] * 64 + [e_vec] * 64
    ctx._chroma_cqt = np.stack(cols, axis=1)

    seq = _calc_chord_sequence(ctx)
    assert len(seq) == 32
    assert set(seq) == {"A", "E"}, f"Unexpected hallucinated chords: {set(seq)}"


def test_extended_chord_qualities_and_parsimony():
    targets = ["C", "Am", "Cmaj7", "G7", "Dm7", "Bm7b5", "F#dim7", "Gsus4", "Caug", "N"]
    cols = []
    for cname in targets:
        if cname == "N":
            cols.append(np.zeros(12, dtype=np.float64))
        else:
            cols.append(EXTENDED_CHORD_TEMPLATES[EXTENDED_CHORD_INDEX[cname]])
    # 各コード4拍ずつ持続させ Viterbi 出力を検証
    beat_chroma = np.repeat(np.stack(cols, axis=1), 4, axis=1)
    chords, confs = viterbi_decode_chords(beat_chroma, extended=True)
    decoded = [chords[i * 4 + 1] for i in range(len(targets))]
    assert decoded == targets, f"Expected {targets}, got {decoded}"
    assert all(c > 0.8 for c in confs)


def test_residual_tension_detection():
    # Cmaj9 = C, E, G, B, D -> core Cmaj7 + tension "9"
    cmaj9 = _pc_vec(["C", "E", "G", "B", "D"])
    t_maj9 = detect_tensions(cmaj9, "Cmaj7")
    assert "9" in t_maj9

    # Cadd9 = C, E, G, D -> core C + tension "add9"
    cadd9 = _pc_vec(["C", "E", "G", "D"])
    t_add9 = detect_tensions(cadd9, "C")
    assert "add9" in t_add9

    # Pure C triad -> no false-positive tensions
    c_pure = _pc_vec(["C", "E", "G"])
    assert detect_tensions(c_pure, "C") == []


def test_slash_chords_bassline_and_inversions():
    # 16拍: C/E (1st), G7/B (1st), Am (root), F/G (non_chord_bass)
    chords_seq = ["C", "G7", "Am", "F"] * 4
    bass_seq = ["E", "B", "A", "G"] * 4
    harm_cols = [EXTENDED_CHORD_TEMPLATES[EXTENDED_CHORD_INDEX[c]] for c in chords_seq]
    bass_cols = [_pc_vec([b]) for b in bass_seq]
    frame_harm = np.repeat(np.stack(harm_cols, axis=1), 10, axis=1)
    frame_bass = np.repeat(np.stack(bass_cols, axis=1), 10, axis=1)
    beat_frames = np.arange(0, 160, 10)

    beats, _ = extract_beat_chord_sequence(
        chroma_cqt=frame_harm,
        beat_frames=beat_frames,
        sr=22050,
        hop_length=512,
        extended=True,
        bass_chroma=frame_bass,
    )
    assert len(beats) == 16
    assert beats[0]["slash_chord"] == "C/E"
    assert beats[0]["is_slash"] is True
    assert beats[0]["inversion"] == "1st"
    assert beats[1]["slash_chord"] == "G7/B"
    assert beats[1]["inversion"] == "1st"
    assert beats[2]["is_slash"] is False
    assert beats[2]["inversion"] == "root"
    assert beats[3]["slash_chord"] == "F/G"
    assert beats[3]["inversion"] == "non_chord_bass"


def test_passing_chords_half_beat_detection():
    # 8拍 (各拍10フレーム): 拍0前半=C, 後半(frame 5..9)=G7(経過和音), 拍1=Am ...
    c_vec = EXTENDED_CHORD_TEMPLATES[EXTENDED_CHORD_INDEX["C"]]
    g7_vec = EXTENDED_CHORD_TEMPLATES[EXTENDED_CHORD_INDEX["G7"]]
    am_vec = EXTENDED_CHORD_TEMPLATES[EXTENDED_CHORD_INDEX["Am"]]
    f_vec = EXTENDED_CHORD_TEMPLATES[EXTENDED_CHORD_INDEX["F"]]

    frames = []
    for b in range(8):
        if b == 0:
            frames.extend([c_vec] * 5 + [g7_vec] * 5)
        elif b == 1:
            frames.extend([am_vec] * 10)
        elif b == 2:
            frames.extend([f_vec] * 5 + [g7_vec] * 5)
        else:
            frames.extend([c_vec] * 10)
    frame_chroma = np.stack(frames, axis=1)
    beat_frames = np.arange(0, 80, 10)

    beats, _ = extract_beat_chord_sequence(frame_chroma, beat_frames, sr=22050, hop_length=512)
    passing = extract_passing_chords(frame_chroma, beat_frames, beats, sr=22050, hop_length=512)
    assert len(passing) >= 1
    assert any(p["beat_pos"] == 0.5 or p["beat_pos"] == 2.5 for p in passing)


def test_secondary_dominant_borrowed_and_short_tonicization():
    is_b_d7, sec_d7 = classify_chord_function("D7", "C", "major", next_chord="G")
    assert sec_d7 == "V7/V"
    assert is_b_d7 is False

    is_b_fm, sec_fm = classify_chord_function("Fm", "C", "major", next_chord="C")
    assert sec_fm is None
    assert is_b_fm is True

    # 32拍 C major の途中 4拍だけ F# major へ瞬間転調 -> short_key が捉えて is_tonicization=True
    c_bar = ["C", "F", "G", "C"]
    fs_bar = ["F#", "B", "C#7", "F#"]
    seq = c_bar * 3 + fs_bar + c_bar * 4
    beat_chroma = np.stack([EXTENDED_CHORD_TEMPLATES[EXTENDED_CHORD_INDEX[c]] for c in seq], axis=1)
    frame_chroma = np.repeat(beat_chroma, 10, axis=1)
    beat_frames = np.arange(0, len(seq) * 10, 10)

    beats, _ = extract_beat_chord_sequence(frame_chroma, beat_frames, sr=22050, hop_length=512)
    assert any(b["is_tonicization"] for b in beats[12:16])


def test_multioctave_voicing_register_close_vs_open():
    # 84-bin CQT (C1..B7): 拍0..3 は中音域クローズボイシング (C4,E4,G4), 拍4..7 は広域オープン (C2,G3,E5,B6)
    cqt_mag = np.zeros((84, 80), dtype=np.float64)
    # C4 = bin 36, E4 = 40, G4 = 43
    for b_idx in (36, 40, 43):
        cqt_mag[b_idx, :40] = 1.0
    # C2 = bin 12, G3 = 31, E5 = 52, B6 = 71
    for b_idx in (12, 31, 52, 71):
        cqt_mag[b_idx, 40:] = 1.0

    chroma = np.sum(cqt_mag.reshape(7, 12, 80), axis=0)
    beat_frames = np.arange(0, 80, 10)
    beats, _ = extract_beat_chord_sequence(chroma, beat_frames, sr=22050, hop_length=512, cqt_mag=cqt_mag)

    close_spread = np.mean([b["voicing"]["voicing_spread_semitones"] for b in beats[:4]])
    open_spread = np.mean([b["voicing"]["voicing_spread_semitones"] for b in beats[4:]])
    assert open_spread > close_spread * 3.0
    assert beats[4]["voicing"]["active_octaves"] >= 3


def test_quality_aware_idyom_and_v2_2_tags():
    # 8回反復ジャズ循環 vs ランダム拡張和音
    jazz_loop = ["Cmaj7", "Am7", "Dm7", "G7"] * 8
    rng = np.random.default_rng(7)
    pool = ["Cmaj7", "D7", "Em7", "F#m7b5", "G#dim7", "Aaug", "Bsus4", "D#", "Fm7", "A#7"]
    wild = [pool[int(i)] for i in rng.integers(0, len(pool), size=32)]

    def run_seq(seq_names):
        bc = np.stack([EXTENDED_CHORD_TEMPLATES[EXTENDED_CHORD_INDEX[c]] for c in seq_names], axis=1)
        fc = np.repeat(bc, 10, axis=1)
        bf = np.arange(0, len(seq_names) * 10, 10)
        return analyze_harmonics_payload(fc, bf, sr=22050, hop_length=512, duration_sec=16.0)

    p_loop = run_seq(jazz_loop)
    p_wild = run_seq(wild)

    assert p_loop["schema_version"] == "2.0"
    assert p_loop["summary"]["seventh_chord_rate"] > 0.9
    assert p_loop["summary"]["loop_coverage"] == 1.0
    assert p_loop["summary"]["harmonic_surprise_local"] < p_wild["summary"]["harmonic_surprise_local"]

    tags = build_harmonics_tags(p_loop)
    assert "SEVENTH_CHORD_RATE" in tags
    assert "SLASH_CHORD_RATE" in tags
    assert "PASSING_CHORD_RATE" in tags


def test_extract_harmonics_from_stems_and_cpu_daemon_handler():
    # 4秒間の合成ステレオ/モノラルステム波形 (C -> G7 進行 + bass E/B 分数コード)
    sr = 22050
    t = np.linspace(0, 4.0, sr * 4, endpoint=False)
    # 前半2秒: C major (C4, E4, G4) + bass E2
    # 後半2秒: G7 (G3, B3, D4, F4) + bass B1
    other = np.zeros_like(t, dtype=np.float32)
    bass = np.zeros_like(t, dtype=np.float32)
    half = len(t) // 2
    for f in (261.63, 329.63, 392.00):
        other[:half] += 0.25 * np.sin(2 * np.pi * f * t[:half])
    bass[:half] = 0.5 * np.sin(2 * np.pi * 82.41 * t[:half])  # E2
    for f in (196.00, 246.94, 293.66, 349.23):
        other[half:] += 0.20 * np.sin(2 * np.pi * f * t[half:])
    bass[half:] = 0.5 * np.sin(2 * np.pi * 61.74 * t[half:])  # B1
    mix = other + bass

    payload = extract_harmonics_from_stems({"mix": mix, "other": other, "bass": bass}, sr=sr)
    assert payload["schema_version"] == "2.0"
    assert payload["source"] == "other+bass"
    assert payload["beat_count"] >= 4
    assert payload["summary"]["voicing_spread_mean"] > 0.0

    # CPU デーモン handle_extract_harmonics のファイル mmap 経由テスト
    with tempfile.TemporaryDirectory() as tmp:
        mix_p = os.path.join(tmp, "mix.npy")
        other_p = os.path.join(tmp, "other.npy")
        bass_p = os.path.join(tmp, "bass.npy")
        np.save(mix_p, mix)
        np.save(other_p, other)
        np.save(bass_p, bass)
        resp = handle_extract_harmonics(
            {
                "sr": sr,
                "stems": {
                    "mix": {"storage_type": "file", "file_path": mix_p, "shape": list(mix.shape), "dtype": "float32"},
                    "other": {"storage_type": "file", "file_path": other_p, "shape": list(other.shape), "dtype": "float32"},
                    "bass": {"storage_type": "file", "file_path": bass_p, "shape": list(bass.shape), "dtype": "float32"},
                },
            }
        )
        assert resp["status"] == "success"
        assert resp["harmonics"]["schema_version"] == "2.0"
        assert resp["harmonics"]["beat_count"] >= 4
