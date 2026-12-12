"""
test_stereo_spatial.py
======================
ステレオ音場・M/S・帯域別幅・IPD・ITD・モノラル互換性解析 (analyzer/stereo_spatial.py) の単体テスト。
"""

import numpy as np

from analyzer.stereo_spatial import extract_stereo_features
from flac_tagger import build_flac_tags, build_stereo_tags


def test_mono_signal_has_zero_width_and_unit_correlation():
    sr = 44100
    t = np.linspace(0, 2.0, sr * 2, endpoint=False)
    mono = 0.5 * np.sin(2 * np.pi * 440.0 * t)
    stereo_same = np.stack([mono, mono], axis=0)

    res = extract_stereo_features(stereo_same, sr)
    assert res["is_stereo"] is True
    assert abs(res["lr_rms_balance_db"]) < 0.01
    assert abs(res["lr_pan_index"]) < 0.001
    assert res["lr_correlation"]["mean"] > 0.999
    assert res["lr_correlation"]["neg_ratio"] == 0.0
    assert res["ms_energy"]["width_ratio"] < 1e-4
    assert abs(res["ipd"]["mean_deg"]) < 1.0
    assert abs(res["itd"]["delay_ms"]) < 0.05
    assert res["mono_compatibility"]["mono_loss_db"] > -0.05
    assert res["mono_compatibility"]["is_compatible"] is True


def test_lr_rms_balance_left_panned():
    sr = 44100
    t = np.linspace(0, 2.0, sr * 2, endpoint=False)
    sig = 0.4 * np.sin(2 * np.pi * 1000.0 * t)
    # 左が +6.02 dB 大きい (振幅2倍)
    y = np.stack([sig, sig * 0.5], axis=0)

    res = extract_stereo_features(y, sr)
    assert 5.9 <= res["lr_rms_balance_db"] <= 6.15
    assert res["lr_pan_index"] < -0.3


def test_inverted_phase_detected_as_incompatible():
    sr = 44100
    t = np.linspace(0, 2.0, sr * 2, endpoint=False)
    sig = 0.4 * np.sin(2 * np.pi * 500.0 * t)
    y = np.stack([sig, -sig], axis=0)

    res = extract_stereo_features(y, sr)
    assert res["lr_correlation"]["mean"] < -0.99
    assert res["lr_correlation"]["neg_ratio"] == 1.0
    assert res["ms_energy"]["width_ratio"] > 0.99
    assert abs(res["ipd"]["mean_deg"]) > 175.0
    assert res["mono_compatibility"]["mono_loss_db"] < -30.0
    assert res["mono_compatibility"]["is_compatible"] is False


def test_frequency_dependent_width_mono_sub_wide_high():
    sr = 44100
    t = np.linspace(0, 2.0, sr * 2, endpoint=False)
    rng = np.random.default_rng(42)
    # 低域 70Hz は完全モノラル、中高域 3500Hz は逆相ワイド
    sub = 0.5 * np.sin(2 * np.pi * 70.0 * t)
    high_l = 0.3 * np.sin(2 * np.pi * 3500.0 * t)
    high_r = -high_l + 0.02 * rng.standard_normal(len(t))
    y = np.stack([sub + high_l, sub + high_r], axis=0)

    res = extract_stereo_features(y, sr)
    assert res["band_width"]["sub"]["width_ratio"] < 0.05
    assert res["band_width"]["sub"]["correlation"] > 0.95
    assert res["band_width"]["presence"]["width_ratio"] > 0.90
    assert res["mono_compatibility"]["worst_band"] == "presence"


def test_gcc_phat_itd_estimates_known_sample_delay():
    sr = 44100
    rng = np.random.default_rng(123)
    n = sr * 2
    base = rng.standard_normal(n) * 0.2
    delay_samples = 15  # 15 / 44100 = +0.3401 ms (R lags L)
    left = base
    right = np.concatenate([np.zeros(delay_samples), base[:-delay_samples]])
    y = np.stack([left, right], axis=0)

    res = extract_stereo_features(y, sr)
    expected_ms = delay_samples * 1000.0 / sr
    assert abs(res["itd"]["delay_ms"] - expected_ms) < 0.05, f"got {res['itd']}"
    assert res["itd"]["confidence"] > 0.5


def test_stereo_tags_integration():
    sr = 44100
    t = np.linspace(0, 1.0, sr, endpoint=False)
    y = np.stack([0.4 * np.sin(2 * np.pi * 440.0 * t), 0.3 * np.sin(2 * np.pi * 440.0 * t + 0.5)], axis=0)
    stereo = extract_stereo_features(y, sr)

    tags = build_stereo_tags(stereo)
    for k in ("STEREO_WIDTH", "STEREO_CORRELATION", "STEREO_LR_BALANCE_DB", "STEREO_MONO_LOSS_DB", "STEREO_ITD_MS", "STEREO_IPD_DEG"):
        assert k in tags, f"Missing stereo tag {k}"

    full_tags = build_flac_tags(
        librosa_data={"mix": {"stereo": stereo}, "demucs": {"guitar": {"stereo": stereo}}},
        essentia_data={},
        tensor_data={},
    )
    assert "STEREO_WIDTH" in full_tags
    assert "DEMUCS_GUITAR_STEREO_WIDTH" in full_tags
