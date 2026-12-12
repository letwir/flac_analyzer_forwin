"""Regression coverage for frame statistics, section units, and chord resolution."""
from pathlib import Path
from types import SimpleNamespace

import librosa
import numpy as np
import pytest

from analyzer.core import AudioContext, FIXED_SEQ_FRAMES
from analyzer.essentia_dsp import (
    _TONAL_CHORD_SOURCES, _calc_beat_chord_sequence, _calc_chord_sequence,
)
from analyzer.harmonics_chords import CHORD_INDEX, CHORD_TEMPLATES
from analyzer.librosa_dsp import _build_raw_features, extract_section
from analyzer.librosa_dynamics import LibrosaDynamicsPlugin, extract_rms_obj
from analyzer.librosa_spectral import LibrosaSpectralPlugin, extract_centroid_obj
from analyzer.librosa_tonal import LibrosaTonalPlugin
from analyzer.types_features import (
    ChromaFeatures, GrooveFeatures, HilbertFeatures, KeyFeatures, MfccFeatures,
    OnsetFeatures, PeakFeatures, RawFeatures, ScipyStatsFeatures, SectionFeatures,
    SpectralRolloffFeatures, TempogramFeatures, TonnetzFeatures, ZcrFeatures,
)

SR = 22050
HOP = 512


def _tone(freq=440.0, seconds=3.0, amplitude=0.4):
    t = np.arange(round(SR * seconds)) / SR
    return (amplitude * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _build(ctx=None, **features):
    """Exercise the facade assembler without unrelated expensive extractors."""
    defaults = dict(
        energy=0.0, bpm=120.0, dominant_pitch="A", contrast=[], mfccs=[],
        rolloff=SpectralRolloffFeatures(), beat_stability=0.0, beat_regularity=None,
        snr=None, spectral_bandwidth=0.0, flatness=0.0, zcr=ZcrFeatures(),
        tonnetz=TonnetzFeatures([], [], [], []), section=SectionFeatures(),
        groove=GrooveFeatures(), key_feat=KeyFeatures(), tempogram=TempogramFeatures(),
        onset=OnsetFeatures(), rms_feat=extract_rms_obj(ctx) if ctx else None,
        cent_feat=extract_centroid_obj(ctx) if ctx else None,
        mfcc_feat=MfccFeatures([], [], [], []),
        chroma_feat=ChromaFeatures([], [], [], [], [], 0.0, 0.0, 0.0, []),
        scipy_stats_feat=ScipyStatsFeatures(), hilbert_feat=HilbertFeatures(),
        peak_feat=PeakFeatures(), ctx=ctx,
    )
    defaults.update(features)
    return _build_raw_features(**defaults)


def test_statistics_objects_plugins_and_raw_propagation():
    ctx = AudioContext(np.concatenate((_tone(220, 1, 0.1), _tone(1760, 2, 0.7))), SR)
    frame_rms = librosa.feature.rms(S=ctx.spectro)[0]
    frame_cent = ctx.centroid
    rms, cent = extract_rms_obj(ctx), extract_centroid_obj(ctx)
    dynamics = LibrosaDynamicsPlugin().extract(ctx)
    spectral = LibrosaSpectralPlugin().extract(ctx)
    raw = _build(rms_feat=rms, cent_feat=cent)
    scalars = raw.to_postgres_dict("mix")["scalars"]
    for prefix, frames, obj, plugin in (
        ("rms", frame_rms, rms, dynamics), ("centroid", frame_cent, cent, spectral),
    ):
        assert obj.median > 0
        for suffix, expected in (("min", np.min(frames)), ("median", np.median(frames)),
                                 ("max", np.max(frames))):
            assert getattr(obj, "peak" if suffix == "max" else suffix) == pytest.approx(expected)
            key = f"{prefix}_{suffix}"
            assert plugin[key] == pytest.approx(expected)
            assert getattr(raw, key) == pytest.approx(expected)
            assert scalars[key] == pytest.approx(expected)


@pytest.mark.parametrize("source,signal", [
    ("bass", _tone()), ("vocals", _tone()), ("mix", np.array([], dtype=np.float32)),
    ("mix", _tone(seconds=0.9)), ("mix", np.zeros(SR * 2, dtype=np.float32)),
    ("mix", _tone(amplitude=1e-10)),
])
def test_section_ineligible_audio(source, signal):
    assert extract_section(AudioContext(signal, SR, source)) == SectionFeatures(0, 0.0, 0.0)


@pytest.mark.parametrize("signal", [_tone(seconds=12), np.full(SR * 6, 0.2, dtype=np.float32)])
def test_section_stationary_audio_has_no_false_boundaries(signal):
    ctx = AudioContext(signal, SR)
    ctx._tempobeat = (0.0, np.empty(0, dtype=np.int32))
    assert extract_section(ctx) == SectionFeatures(1, 0.0, 0.0)


def _injected_sections(monkeypatch, beats, lengths=(12, 20, 16), rms_values=(0.1, 0.8, 0.3)):
    n = sum(lengths)
    chroma = np.zeros((12, n), dtype=float)
    rms = np.repeat(rms_values, lengths)
    centroid = np.repeat((300.0, 5000.0, 1200.0), lengths)
    offset = 0
    for pitch, length in zip((0, 6, 9), lengths):
        chroma[pitch, offset:offset + length] = 1.0
        offset += length
    ctx = SimpleNamespace(source="mix", sr=2048, y=np.tile([-1.0, 1.0], n * HOP // 2),
                          spectro=np.zeros((1025, n)), chroma=chroma, centroid=centroid,
                          tempobeat=(120.0, np.asarray(beats, dtype=np.int32)),
                          onset_env=np.zeros(n))
    monkeypatch.setattr(librosa.feature, "rms", lambda **kw: rms[np.newaxis, :])
    return ctx


@pytest.mark.parametrize("beat_pooled", [False, True])
def test_section_balanced_features_interval_pooling_and_seconds(monkeypatch, beat_pooled):
    import analyzer.structure_ssm as structure
    beats = np.arange(0, 48, 2) if beat_pooled else [1, 9]
    ctx = _injected_sections(monkeypatch, beats)
    captured = []
    original = structure.compute_ssm

    def capture(features):
        captured.append(features.copy())
        return original(features)

    monkeypatch.setattr(structure, "compute_ssm", capture)
    result = extract_section(ctx)
    assert result.section_count == 3
    assert result.section_length_std == pytest.approx(np.std([3.0, 5.0, 4.0]), abs=0.3)
    assert result.drop_position == pytest.approx(0.25, abs=0.05)
    features = captured[0]
    assert features.shape == (14, 24)
    np.testing.assert_allclose(np.linalg.norm(features[:12], axis=0), 1.0)
    assert features[12].max() == pytest.approx(2.0)
    assert features[13].max() == pytest.approx(1.5)


def test_section_pools_intervals_instead_of_sampling_beats(monkeypatch):
    import analyzer.structure_ssm as structure
    ctx = _injected_sections(monkeypatch, np.arange(0, 48, 4))
    # On-beat transients are all C; interiors retain the actual section harmony.
    ctx.chroma[:, ::4] = 0
    ctx.chroma[0, ::4] = 1
    captured = []
    original = structure.compute_ssm
    monkeypatch.setattr(structure, "compute_ssm", lambda f: (captured.append(f.copy()), original(f))[1])
    assert extract_section(ctx).section_count >= 3
    assert captured[0][6, 4] > captured[0][0, 4]


def test_section_drop_uses_energy_rise_not_largest_novelty(monkeypatch):
    ctx = _injected_sections(monkeypatch, [], rms_values=(0.1, 0.2, 1.0))
    result = extract_section(ctx)
    assert result.section_count >= 3
    assert result.drop_position == pytest.approx(8 / 12, abs=0.06)


def test_section_drop_onset_fallback(monkeypatch):
    ctx = _injected_sections(monkeypatch, [], rms_values=(0.5, 0.5, 0.5))
    ctx.onset_env[24] = 1.0
    assert extract_section(ctx).drop_position == pytest.approx(0.5)


def test_section_internal_errors_propagate(monkeypatch):
    import analyzer.structure_ssm as structure
    ctx = _injected_sections(monkeypatch, [])

    def fail(_):
        raise RuntimeError("regression sentinel")

    monkeypatch.setattr(structure, "compute_ssm", fail)
    with pytest.raises(RuntimeError, match="regression sentinel"):
        extract_section(ctx)


def test_section_three_contrasting_audio_segments():
    y = np.concatenate((_tone(130.81, 6, 0.1), _tone(2959.96, 10, 0.8), _tone(440, 8, 0.3)))
    ctx = AudioContext(y, SR)
    ctx._tempobeat = (0.0, np.empty(0, dtype=np.int32))
    result = extract_section(ctx)
    assert result.section_count >= 3
    assert result.section_length_std >= 0.0
    assert 0.0 <= result.drop_position <= 1.0


def test_section_real_flac_if_present():
    path = Path(__file__).resolve().parents[1] / "testFLAC/01_08_Reply.flac"
    if not path.is_file():
        pytest.skip("optional real-audio fixture unavailable")
    y, sr = librosa.load(path, sr=SR, mono=True)
    result = extract_section(AudioContext(y, sr))
    assert result.section_count >= 2
    assert np.isfinite(result.section_length_std) and result.section_length_std >= 0.0
    assert 0.0 <= result.drop_position <= 1.0


def _chord_context(names, frames_per_chord=22, source="mix", silent=True):
    ctx = AudioContext(np.zeros(SR, dtype=np.float32) if silent else _tone(), SR, source)
    ctx._chroma_cqt = np.repeat(np.column_stack([
        CHORD_TEMPLATES[CHORD_INDEX[name]] for name in names
    ]), frames_per_chord, axis=1)
    ctx._tempobeat = (120.0, np.arange(0, ctx._chroma_cqt.shape[1], frames_per_chord, dtype=np.int32))
    return ctx


@pytest.mark.parametrize("silent", [True, False])
@pytest.mark.parametrize("source", ["mix", "vocals"])
def test_fast_one_beat_progression_preserved(source, silent):
    progression = ["C", "G", "Am", "F"] * 16
    ctx = _chord_context(progression, source=source, silent=silent)
    if silent:
        # This must never be read for synthetic chroma over silent audio.
        ctx._tempobeat = None
    result = _calc_beat_chord_sequence(ctx)
    assert len(result) == 64 > FIXED_SEQ_FRAMES
    assert [r["chord"] for r in result] == progression
    for i, row in enumerate(result):
        assert set(row) == {"beat", "time_sec", "chord", "chord_full", "conf"}
        assert isinstance(row["beat"], int) and row["beat"] == i
        assert isinstance(row["time_sec"], float)
        assert row["time_sec"] == pytest.approx(i * 22 * HOP / SR, abs=1e-4)
        assert row["chord_full"] == row["chord"]
        assert isinstance(row["conf"], float) and 0.0 <= row["conf"] <= 1.0
    if silent:
        assert ctx._tempobeat is None
    else:
        assert ctx._tempobeat is not None


def test_tonal_sources_and_empty_or_ineligible_chroma():
    assert _TONAL_CHORD_SOURCES == ("mix", "bass", "vocals", "vocal", "piano", "guitar", "other")
    for source in _TONAL_CHORD_SOURCES:
        ctx = _chord_context(["A", "E"], source=source)
        assert set(_calc_chord_sequence(ctx)) == {"A", "E"}
        assert _calc_beat_chord_sequence(ctx)
    ctx = _chord_context(["A"], source="drums")
    assert _calc_chord_sequence(ctx) == ["C"] * 32
    assert _calc_beat_chord_sequence(ctx) == []
    ctx = _chord_context(["A"])
    ctx._chroma_cqt = np.empty((12, 0))
    assert _calc_chord_sequence(ctx) == ["C"] * 32
    assert _calc_beat_chord_sequence(ctx) == []


@pytest.mark.parametrize("n_frames", [1, 7, 32, 129])
def test_legacy_chords_always_exactly_32(n_frames):
    ctx = _chord_context(["Am"], frames_per_chord=n_frames)
    assert _calc_chord_sequence(ctx) == ["Am"] * 32
    ctx._chroma_cqt[:] = 0
    assert _calc_chord_sequence(ctx) == ["C"] * 32


def test_legacy_chords_vote_before_pooling_no_cross_chord_hallucinations():
    # Each bin contains two different chords; their mean can resemble a third.
    ctx = _chord_context(["A", "E"] * 64, frames_per_chord=1)
    result = _calc_chord_sequence(ctx)
    assert len(result) == 32
    assert set(result).issubset({"A", "E"})
    # Energy/confidence weighting must beat a low-energy frame-count majority.
    a, e = (CHORD_TEMPLATES[CHORD_INDEX[c]] for c in ("A", "E"))
    ctx._chroma_cqt = np.tile(np.column_stack((a * 0.01, a * 0.01, e)), (1, 32))
    assert _calc_chord_sequence(ctx) == ["E"] * 32
    ctx._chroma_cqt = np.repeat(np.column_stack((a, e)), 64, axis=1)
    assert set(_calc_chord_sequence(ctx)) == {"A", "E"}


def test_beat_chords_raw_plugin_and_serialization(monkeypatch):
    import analyzer.librosa_dsp as dsp
    ctx = _chord_context(["C", "G", "Am", "F"] * 12)
    monkeypatch.setattr(dsp, "_calc_vocal_f0_seq", lambda _: None)
    expected = _calc_beat_chord_sequence(ctx)
    plugin = LibrosaTonalPlugin().extract(ctx)
    raw = _build(ctx=ctx)
    assert plugin["chord_sequence_beat"] == raw.chord_sequence_beat == expected
    assert plugin["chord_sequence"] == raw.chord_sequence
    sequences = raw.to_postgres_dict("mix")["sequences"]
    assert sequences["chord_sequence_beat"] == expected
    assert len(sequences["chord_sequence_beat"]) == 48
    assert len(sequences["chord_sequence"]) == 32
    assert "chord_sequence_beat" not in RawFeatures().to_postgres_dict("mix")["sequences"]


def test_beat_chords_keep_extended_quality_and_explicit_silent_fallback(monkeypatch):
    import analyzer.harmonics_chords as chords
    ctx = _chord_context(["C"])
    calls = []

    def estimate(chroma, beats, **kwargs):
        calls.append((chroma, beats, kwargs))
        return [{"beat": np.int32(0), "time_sec": np.float64(0.5),
                 "chord": "Cmaj7", "chord_full": "Cmaj7/E", "conf": np.float64(0.9),
                 "roman": "I"}], chroma

    monkeypatch.setattr(chords, "extract_beat_chord_sequence", estimate)
    assert _calc_beat_chord_sequence(ctx) == [
        {"beat": 0, "time_sec": 0.5, "chord": "Cmaj7", "chord_full": "Cmaj7/E", "conf": 0.9}
    ]
    _, beats, kwargs = calls[0]
    assert beats.dtype == np.int32 and beats.size == 0
    assert kwargs == {"sr": SR, "hop_length": HOP, "extended": True}
