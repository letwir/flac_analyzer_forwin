"""
analyzer/stereo_spatial.py
==========================
ステレオ音場・空間定位解析モジュール（CPU専用・VRAM 0 MB・SHM追加容量 0）。
モノラル化直前のステレオ波形 (2, N) から以下の7領域の特徴量を純粋関数として抽出する:
  1. L/R RMS Balance (左右音量偏差・パン指標 + 32フレーム時系列)
  2. L/R Correlation (左右相関 mean / p05 / min / 逆相率 + 32フレーム時系列)
  3. Mid/Side Energy Ratio (ステレオ幅・S/M dB比 + 32フレーム時系列)
  4. Frequency-dependent Width (5帯域別の幅・相関・IPD・モノラル損失)
  5. Interchannel Phase Difference (パワー重み付き円周統計 IPD / コヒーレンス / 位相分散)
  6. Interchannel Time Difference (GCC-PHAT サブサンプル補間 ITD + 信頼度)
  7. Mono Compatibility (モノラル合算エネルギー損失 dB・最悪帯域・互換判定)
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy.signal import stft as scipy_stft

from .core import FIXED_SEQ_FRAMES

STEREO_BANDS: list[tuple[str, float, float]] = [
    ("sub", 20.0, 120.0),
    ("low", 120.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("presence", 2000.0, 6000.0),
    ("air", 6000.0, 22050.0),
]


def _normalize_stereo_array(y: np.ndarray) -> tuple[np.ndarray, np.ndarray, bool]:
    """
    任意形状の波形を (L, R, is_stereo) へ正規化する。
    1次元またはチャンネル数 1 の場合は (y, y, False) を返す。
    """
    arr = np.asarray(y, dtype=np.float64)
    if arr.ndim == 1:
        return arr, arr, False
    if arr.ndim == 2:
        if arr.shape[0] == 2:
            return arr[0], arr[1], True
        if arr.shape[1] == 2:
            return arr[:, 0], arr[:, 1], True
        if arr.shape[0] == 1:
            return arr[0], arr[0], False
        if arr.shape[1] == 1:
            return arr[:, 0], arr[:, 0], False
        return arr[0], arr[1], True
    flat = arr.reshape(-1)
    return flat, flat, False


def _segment_means_32(values: np.ndarray, n_segments: int = FIXED_SEQ_FRAMES) -> list[float]:
    if len(values) == 0:
        return [0.0] * n_segments
    edges = np.linspace(0, len(values), n_segments + 1)
    out: list[float] = []
    for i in range(n_segments):
        s = int(edges[i])
        e = max(s + 1, int(edges[i + 1]))
        seg = values[s : min(e, len(values))]
        out.append(round(float(np.mean(seg)) if len(seg) > 0 else 0.0, 4))
    return out


def _estimate_gcc_phat_itd(
    left: np.ndarray,
    right: np.ndarray,
    sr: int,
    max_lag_ms: float = 1.5,
) -> tuple[float, float, float]:
    """
    GCC-PHAT により左右チャンネル間の時間差 ITD (ms, samples) とピーク信頼度を推定する。
    符号規約: 正 (+) = 右チャンネルが遅れている (音像は左寄り)、負 (-) = 左が遅れている (右寄り)。
    """
    n = len(left)
    if n < 256 or sr <= 0:
        return 0.0, 0.0, 0.0

    # 計算量を抑えるためエネルギー上位の代表チャンク (最大 ~10 秒分) で平均クロススペクトルを算出
    frame_len = 4096
    hop = 2048
    if n < frame_len:
        n_fft = 1 << (n - 1).bit_length()
        n_fft = max(256, n_fft)
        xl = np.fft.rfft(left, n=n_fft)
        xr = np.fft.rfft(right, n=n_fft)
        cross = xr * np.conj(xl)
    else:
        n_frames = 1 + (n - frame_len) // hop
        # 最大 120 フレームを等間隔サンプリング
        indices = (
            np.linspace(0, n_frames - 1, 120, dtype=np.int64)
            if n_frames > 120
            else np.arange(n_frames, dtype=np.int64)
        )
        win = np.hanning(frame_len)
        n_fft = frame_len * 2
        cross = np.zeros(n_fft // 2 + 1, dtype=np.complex128)
        used = 0
        for idx in indices:
            s = int(idx * hop)
            l_seg = left[s : s + frame_len]
            r_seg = right[s : s + frame_len]
            if float(np.mean(l_seg * l_seg) + np.mean(r_seg * r_seg)) < 1e-8:
                continue
            xl = np.fft.rfft(l_seg * win, n=n_fft)
            xr = np.fft.rfft(r_seg * win, n=n_fft)
            cross += xr * np.conj(xl)
            used += 1
        if used == 0:
            return 0.0, 0.0, 0.0

    mag = np.abs(cross)
    if float(np.max(mag)) < 1e-12:
        return 0.0, 0.0, 0.0

    # PHAT 重み付け (低エネルギービンのノイズ増幅を抑える floor 付き)
    floor = 1e-6 * float(np.max(mag))
    phat = cross / (mag + floor)
    cc = np.fft.irfft(phat, n=n_fft)

    max_shift = max(1, min(n_fft // 2 - 2, int(round(max_lag_ms * sr / 1000.0))))
    # lag in [-max_shift, +max_shift]
    cc_window = np.concatenate((cc[-max_shift:], cc[: max_shift + 1]))
    peak_idx = int(np.argmax(cc_window))
    peak_val = float(cc_window[peak_idx])

    # 放物線補間でサブサンプル精度のラグを算出
    delta = 0.0
    if 0 < peak_idx < len(cc_window) - 1:
        y0 = float(cc_window[peak_idx - 1])
        y1 = float(cc_window[peak_idx])
        y2 = float(cc_window[peak_idx + 1])
        denom = y0 - 2.0 * y1 + y2
        if abs(denom) > 1e-12:
            delta = float(np.clip(0.5 * (y0 - y2) / denom, -0.5, 0.5))

    lag_samples = float(peak_idx - max_shift) + delta
    lag_ms = lag_samples * 1000.0 / float(sr)

    # 信頼度: ピーク値と全体標準偏差の比を [0, 1] へマップ
    bg_std = float(np.std(cc_window)) + 1e-12
    z_score = max(0.0, (peak_val - float(np.mean(cc_window))) / bg_std)
    conf = float(min(1.0, z_score / 8.0))
    return round(lag_ms, 4), round(lag_samples, 3), round(conf, 4)


def extract_stereo_features(
    y_stereo: np.ndarray,
    sr: int,
    n_fft: int = 2048,
    hop_length: int = 1024,
) -> dict[str, Any]:
    """
    ステレオ波形 (2, N) または (N, 2) から7領域のステレオ音場特徴量を算出する純粋関数。
    モノラル入力または無音入力に対しても安全に決定的辞書を返す。
    """
    left, right, is_stereo = _normalize_stereo_array(y_stereo)
    n = min(len(left), len(right))
    if n == 0:
        return {
            "is_stereo": False,
            "lr_rms_balance_db": 0.0,
            "lr_pan_index": 0.0,
            "lr_balance_seq": [0.0] * FIXED_SEQ_FRAMES,
            "lr_correlation": {
                "mean": 1.0,
                "p05": 1.0,
                "min": 1.0,
                "neg_ratio": 0.0,
                "seq": [1.0] * FIXED_SEQ_FRAMES,
            },
            "ms_energy": {
                "width_ratio": 0.0,
                "side_to_mid_db": -60.0,
                "width_seq": [0.0] * FIXED_SEQ_FRAMES,
            },
            "band_width": {},
            "ipd": {
                "mean_deg": 0.0,
                "abs_mean_deg": 0.0,
                "coherence": 1.0,
                "dispersion": 0.0,
            },
            "itd": {
                "delay_ms": 0.0,
                "delay_samples": 0.0,
                "confidence": 0.0,
            },
            "mono_compatibility": {
                "mono_loss_db": 0.0,
                "worst_band": "none",
                "worst_band_loss_db": 0.0,
                "is_compatible": True,
            },
        }

    left = left[:n]
    right = right[:n]
    eps = 1e-12

    # 1. 短時間窓 (約 200ms ステップ) での L/R Balance・Correlation・M/S Width 時系列
    target_win = max(256, int(round(0.2 * max(sr, 1))))
    win_len = max(1, min(n, target_win))
    n_blocks = max(1, n // win_len)
    trimmed = n_blocks * win_len
    l_blk = left[:trimmed].reshape(n_blocks, win_len)
    r_blk = right[:trimmed].reshape(n_blocks, win_len)

    e_l_blk = np.sum(l_blk * l_blk, axis=1)
    e_r_blk = np.sum(r_blk * r_blk, axis=1)
    rms_l_blk = np.sqrt(e_l_blk / win_len)
    rms_r_blk = np.sqrt(e_r_blk / win_len)
    tot_rms_blk = np.sqrt((e_l_blk + e_r_blk) / (2.0 * win_len))

    # アクティブ区間ゲート (-60 dBFS またはピークの 0.1%)
    rms_gate = max(1e-4, float(np.max(tot_rms_blk)) * 1e-3)
    active_mask = tot_rms_blk >= rms_gate
    if not np.any(active_mask):
        active_mask = np.ones(n_blocks, dtype=bool)

    pan_blk = (rms_r_blk - rms_l_blk) / (rms_r_blk + rms_l_blk + eps)

    # ブロック別相関
    l_zero = l_blk - np.mean(l_blk, axis=1, keepdims=True)
    r_zero = r_blk - np.mean(r_blk, axis=1, keepdims=True)
    corr_num = np.sum(l_zero * r_zero, axis=1)
    corr_den = np.sqrt(np.sum(l_zero * l_zero, axis=1) * np.sum(r_zero * r_zero, axis=1)) + eps
    corr_blk = np.clip(corr_num / corr_den, -1.0, 1.0)

    # ブロック別 M/S 幅
    m_blk = (l_blk + r_blk) * (1.0 / math.sqrt(2.0))
    s_blk = (l_blk - r_blk) * (1.0 / math.sqrt(2.0))
    e_m_blk = np.sum(m_blk * m_blk, axis=1)
    e_s_blk = np.sum(s_blk * s_blk, axis=1)
    width_blk = np.clip(e_s_blk / (e_m_blk + e_s_blk + eps), 0.0, 1.0)

    # 全体 L/R Balance (アクティブ区間総エネルギー基準)
    active_el = float(np.sum(e_l_blk[active_mask]))
    active_er = float(np.sum(e_r_blk[active_mask]))
    rms_l_total = math.sqrt(active_el / max(1, int(np.sum(active_mask)) * win_len))
    rms_r_total = math.sqrt(active_er / max(1, int(np.sum(active_mask)) * win_len))
    lr_balance_db = float(
        np.clip(20.0 * math.log10((rms_l_total + eps) / (rms_r_total + eps)), -60.0, 60.0)
    )
    lr_pan_index = float((rms_r_total - rms_l_total) / (rms_r_total + rms_l_total + eps))

    # 全体相関
    l_act = left - float(np.mean(left))
    r_act = right - float(np.mean(right))
    corr_global = float(
        np.clip(
            float(np.dot(l_act, r_act))
            / (math.sqrt(float(np.dot(l_act, l_act)) * float(np.dot(r_act, r_act))) + eps),
            -1.0,
            1.0,
        )
    )
    active_corrs = corr_blk[active_mask]
    corr_p05 = float(np.percentile(active_corrs, 5))
    corr_min = float(np.min(active_corrs))
    neg_corr_ratio = float(np.mean(active_corrs < 0.0))

    # 全体 Mid/Side & Mono Compatibility
    mid_all = (left + right) * (1.0 / math.sqrt(2.0))
    side_all = (left - right) * (1.0 / math.sqrt(2.0))
    e_m_total = float(np.dot(mid_all, mid_all))
    e_s_total = float(np.dot(side_all, side_all))
    e_tot = e_m_total + e_s_total + eps
    width_global = float(np.clip(e_s_total / e_tot, 0.0, 1.0))
    s_to_m_db = float(np.clip(10.0 * math.log10((e_s_total + eps) / (e_m_total + eps)), -60.0, 60.0))

    # モノラル合算損失: E_M / (E_L + E_R) = E_M / (E_M + E_S)
    mono_loss_db = float(np.clip(10.0 * math.log10((e_m_total + eps) / e_tot), -60.0, 0.0))

    # 2. STFT ベースの帯域別幅・IPD・コヒーレンス・帯域別モノラル互換性
    eff_nfft = min(n_fft, n)
    if eff_nfft >= 64:
        eff_nfft = max(64, 1 << (eff_nfft.bit_length() - 1))
    else:
        eff_nfft = max(1, eff_nfft)
    eff_noverlap = max(0, min(eff_nfft - 1, eff_nfft - min(hop_length, max(1, eff_nfft // 2))))

    freqs, _, xl = scipy_stft(left, fs=sr, nperseg=eff_nfft, noverlap=eff_noverlap)
    _, _, xr = scipy_stft(right, fs=sr, nperseg=eff_nfft, noverlap=eff_noverlap)

    xm = (xl + xr) * (1.0 / math.sqrt(2.0))
    xs = (xl - xr) * (1.0 / math.sqrt(2.0))
    em_spec = np.abs(xm) ** 2
    es_spec = np.abs(xs) ** 2
    cross_spec = xl * np.conj(xr)
    mag_prod = np.abs(xl) * np.abs(xr)

    # 広帯域円周統計 IPD
    cross_sum = complex(np.sum(cross_spec))
    mag_sum = float(np.sum(mag_prod)) + eps
    ipd_mean_deg = float(math.degrees(math.atan2(cross_sum.imag, cross_sum.real)))
    coherence = float(np.clip(abs(cross_sum) / mag_sum, 0.0, 1.0))
    phase_angles = np.abs(np.angle(cross_spec))
    ipd_abs_mean_deg = float(math.degrees(float(np.sum(phase_angles * mag_prod)) / mag_sum))

    band_width: dict[str, dict[str, float]] = {}
    worst_band = "none"
    worst_band_loss_db = 0.0

    for bname, f_lo, f_hi in STEREO_BANDS:
        mask = (freqs >= f_lo) & (freqs < f_hi)
        if not np.any(mask):
            continue
        b_em = float(np.sum(em_spec[mask]))
        b_es = float(np.sum(es_spec[mask]))
        b_tot = b_em + b_es + eps
        b_width = float(np.clip(b_es / b_tot, 0.0, 1.0))
        b_mono_loss = float(np.clip(10.0 * math.log10((b_em + eps) / b_tot), -60.0, 0.0))

        b_cross = complex(np.sum(cross_spec[mask]))
        b_mag_sum = float(np.sum(mag_prod[mask])) + eps
        b_el = float(np.sum(np.abs(xl[mask]) ** 2))
        b_er = float(np.sum(np.abs(xr[mask]) ** 2))
        b_corr = float(np.clip(b_cross.real / (math.sqrt(b_el * b_er) + eps), -1.0, 1.0))
        b_ipd_deg = float(math.degrees(math.atan2(b_cross.imag, b_cross.real)))
        b_coh = float(np.clip(abs(b_cross) / b_mag_sum, 0.0, 1.0))

        band_width[bname] = {
            "width_ratio": round(b_width, 4),
            "correlation": round(b_corr, 4),
            "ipd_deg": round(b_ipd_deg, 2),
            "phase_coherence": round(b_coh, 4),
            "mono_loss_db": round(b_mono_loss, 2),
        }
        # エネルギーが有意な帯域のみ最悪モノラル損失候補にする
        if b_tot > 1e-6 * float(np.sum(em_spec + es_spec) + eps):
            if worst_band == "none" or b_mono_loss < worst_band_loss_db:
                worst_band = bname
                worst_band_loss_db = b_mono_loss

    # 3. GCC-PHAT ITD
    itd_ms, itd_samples, itd_conf = (
        _estimate_gcc_phat_itd(left, right, sr) if is_stereo else (0.0, 0.0, 0.0)
    )

    is_mono_compat = bool(mono_loss_db >= -4.5 and neg_corr_ratio < 0.15)

    return {
        "is_stereo": is_stereo,
        "lr_rms_balance_db": round(lr_balance_db, 3),
        "lr_pan_index": round(lr_pan_index, 4),
        "lr_balance_seq": _segment_means_32(pan_blk),
        "lr_correlation": {
            "mean": round(corr_global, 4),
            "p05": round(corr_p05, 4),
            "min": round(corr_min, 4),
            "neg_ratio": round(neg_corr_ratio, 4),
            "seq": _segment_means_32(corr_blk),
        },
        "ms_energy": {
            "width_ratio": round(width_global, 4),
            "side_to_mid_db": round(s_to_m_db, 2),
            "width_seq": _segment_means_32(width_blk),
        },
        "band_width": band_width,
        "ipd": {
            "mean_deg": round(ipd_mean_deg, 2),
            "abs_mean_deg": round(ipd_abs_mean_deg, 2),
            "coherence": round(coherence, 4),
            "dispersion": round(1.0 - coherence, 4),
        },
        "itd": {
            "delay_ms": itd_ms,
            "delay_samples": itd_samples,
            "confidence": itd_conf,
        },
        "mono_compatibility": {
            "mono_loss_db": round(mono_loss_db, 2),
            "worst_band": worst_band,
            "worst_band_loss_db": round(worst_band_loss_db, 2),
            "is_compatible": is_mono_compat,
        },
    }
