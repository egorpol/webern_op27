#!/usr/bin/env python3
"""Match affine timing (offset, rate) between two local audio recordings.

Computes the affine map from a reference audio timeline (or segment) to a local
target audio file:

    t_target = offset + rate * t_ref

Uses ffmpeg for stream-order decoding (never trusting broken MP3 headers), then
a two-stage DSP pipeline:
1. Coarse global search over (rate, offset) using 25 Hz multi-band log-mel
   spectral flux and 12-bin chroma envelopes via overlap-normalized FFT
   cross-correlation.
2. Fine windowed local-lag estimation at 344.5 Hz (hop 64 at 22.05 kHz) with
   3-point parabolic sub-frame refinement, deterministic RANSAC outlier
   rejection, and ordinary least-squares regression.

Completely offline and local: reads only local audio files and optional local
recording JSON files.

Run with the alignment venv (Python -I supported):
    .venv/bin/python -I scripts/match_offset.py --self-test
    .venv/bin/python -I scripts/match_offset.py \
        --ref sources/recordings/loriod-1961.mp3 \
        --target path/to/local-capture.wav \
        --json validation/runs/audio-sync-2026-12-12/loriod-1961-calibrated.json \
        --movement II
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import functools
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

import numpy as np
from scipy.fft import irfft, next_fast_len, rfft
from scipy.signal import stft

SR = 22050
COARSE_N_FFT = 1024
COARSE_HOP = 882  # Exact 25.0 Hz frame rate at 22050 Hz (22050 / 882 == 25).
FINE_N_FFT = 512
FINE_HOP = 64     # 344.53125 Hz (2.9025 ms/frame); sub-ms with parabolic fit.

DEFAULT_MAX_RATE_DRIFT = 0.05
DEFAULT_MIN_INLIER_RATIO = 0.70
DEFAULT_MIN_CORR = 0.35
DEFAULT_MIN_COARSE_SCORE = 0.35
DEFAULT_MAX_RMS_MS = 10.0
MIN_OVERLAP_S = 3.0
MIN_INLIERS = 4
MIN_LOCAL_CORR = 0.25
MIN_LOCAL_PSR = 3.5
MIN_MEDIAN_PSR = 5.0
RANSAC_TOL_PASS1_S = 0.020
RANSAC_TOL_PASS2_S = 0.012
RATE_BOUND_TOL = 0.0005
SPLICE_CLUSTER_MIN_WINDOWS = 2
SPLICE_CLUSTER_MIN_SHIFT_S = 0.020
SPLICE_CLUSTER_SPREAD_S = 0.020
SPLICE_CLUSTER_MIN_CORR = 0.45
SPLICE_CLUSTER_MIN_PSR = 5.0
MAX_CONTIGUOUS_OUTLIER_RUN = 2


def _mel_filterbank(sr: int, n_fft: int, n_bands: int,
                    fmin: float = 80.0, fmax: float = 8000.0) -> np.ndarray:
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    mel_lo = 2595.0 * math.log10(1.0 + fmin / 700.0)
    mel_hi = 2595.0 * math.log10(1.0 + fmax / 700.0)
    mels = np.linspace(mel_lo, mel_hi, n_bands + 2)
    hz = 700.0 * (10.0 ** (mels / 2595.0) - 1.0)
    fb = np.zeros((n_bands, len(freqs)), dtype=np.float32)
    for i in range(n_bands):
        lo, mid, hi = hz[i], hz[i + 1], hz[i + 2]
        up = (freqs - lo) / max(mid - lo, 1e-9)
        down = (hi - freqs) / max(hi - mid, 1e-9)
        fb[i] = np.maximum(0.0, np.minimum(up, down))
    fb /= np.maximum(fb.sum(axis=1, keepdims=True), 1e-9)
    return fb


def _chroma_filterbank(sr: int, n_fft: int,
                       fmin: float = 65.0, fmax: float = 4200.0) -> np.ndarray:
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    fb = np.zeros((12, len(freqs)), dtype=np.float32)
    mask = (freqs >= fmin) & (freqs <= fmax)
    midi = 69.0 + 12.0 * np.log2(freqs[mask] / 440.0)
    pc = np.mod(midi, 12.0)
    for c in range(12):
        dist = np.abs(pc - c)
        dist = np.minimum(dist, 12.0 - dist)
        fb[c, mask] = np.exp(-0.5 * (dist / 0.45) ** 2)
    fb /= np.maximum(fb.sum(axis=1, keepdims=True), 1e-9)
    return fb


@functools.lru_cache(maxsize=8)
def _filterbanks(sr: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    return (
        _mel_filterbank(sr, COARSE_N_FFT, 12),
        _chroma_filterbank(sr, COARSE_N_FFT),
        _mel_filterbank(sr, FINE_N_FFT, 16),
    )


def decode_audio(path: Path, sr: int = SR) -> np.ndarray:
    """Decode any local audio file to mono float32 PCM via ffmpeg in stream order."""
    if not path.is_file():
        raise FileNotFoundError(f"Audio file not found: {path}")
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error",
        "-i", str(path), "-vn", "-sn", "-dn",
        "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip()
        raise ValueError(f"ffmpeg failed to decode {path}: {err or f'exit {proc.returncode}'}")
    audio = np.frombuffer(proc.stdout, dtype="<f4").copy()
    if len(audio) == 0:
        raise ValueError(f"Decoded audio is empty: {path}")
    if not np.all(np.isfinite(audio)):
        raise ValueError(f"Decoded audio contains non-finite samples: {path}")
    return audio


def slice_segment(audio: np.ndarray, segment: tuple[float, float] | None,
                  sr: int = SR) -> np.ndarray:
    """Slice reference audio to [start, end] seconds with bounds validation."""
    if segment is None:
        return audio
    start_s, end_s = segment
    if not (math.isfinite(start_s) and math.isfinite(end_s)):
        raise ValueError("Segment bounds must be finite numbers.")
    if start_s < 0 or end_s <= start_s:
        raise ValueError(f"Invalid segment [{start_s}, {end_s}]: require 0 <= START < END.")
    duration_s = len(audio) / sr
    if start_s >= duration_s:
        raise ValueError(
            f"Segment start {start_s:.3f} s is at or past audio duration {duration_s:.3f} s."
        )
    if end_s > duration_s + 0.05:
        raise ValueError(
            f"Segment end {end_s:.3f} s exceeds audio duration {duration_s:.3f} s."
        )
    first = round(start_s * sr)
    last = min(len(audio), round(end_s * sr))
    if last <= first:
        raise ValueError(f"Empty segment slice for [{start_s}, {end_s}].")
    return audio[first:last]


def active_normalize(audio: np.ndarray, label: str = "audio") -> np.ndarray:
    """Scale by active RMS so log-compression is invariant to gain and silence padding."""
    if len(audio) == 0:
        raise ValueError(f"{label} is empty.")
    peak = float(np.max(np.abs(audio)))
    if not math.isfinite(peak) or peak < 1e-7:
        raise ValueError(f"{label} is silent or near-silent (peak {peak:.2e}).")
    active = audio[np.abs(audio) > 0.01 * peak]
    rms = float(np.sqrt(np.mean(active.astype(np.float64) ** 2))) if len(active) else 0.0
    if not math.isfinite(rms) or rms < 1e-7:
        raise ValueError(f"{label} active RMS is too low.")
    return (audio / rms).astype(np.float32)


def active_span(audio: np.ndarray, sr: int = SR, pad_s: float = 0.5) -> tuple[float, float]:
    """Return [start_s, end_s] bounding non-silent regions (padded by pad_s)."""
    dur = len(audio) / sr
    block = max(1, int(round(0.1 * sr)))
    n_blocks = len(audio) // block
    if n_blocks < 2:
        return 0.0, dur
    trimmed = audio[:n_blocks * block].reshape(n_blocks, block)
    rms = np.sqrt(np.mean(trimmed.astype(np.float64) ** 2, axis=1))
    peak = float(np.max(rms))
    if peak < 1e-7:
        return 0.0, dur
    idx = np.flatnonzero(rms > 0.005 * peak)
    if len(idx) == 0:
        return 0.0, dur
    lo = max(0.0, float(idx[0]) * block / sr - pad_s)
    hi = min(dur, float(idx[-1] + 1) * block / sr + pad_s)
    return lo, hi


def _extract_coarse_features(audio: np.ndarray, sr: int = SR) -> np.ndarray:
    """Compute 25 Hz multi-band mel flux + chroma flux + excess chroma features."""
    fb_mel_coarse, fb_chroma_coarse, _ = _filterbanks(sr)
    _, _, zxx = stft(
        audio, fs=sr, nperseg=COARSE_N_FFT,
        noverlap=COARSE_N_FFT - COARSE_HOP, boundary="zeros", padded=True,
    )
    mag = np.abs(zxx).astype(np.float32)
    e_mel = np.log1p(20.0 * (fb_mel_coarse @ mag))
    d_mel = np.maximum(0.0, np.diff(e_mel, axis=1, prepend=e_mel[:, :1]))
    e_chr = np.log1p(20.0 * (fb_chroma_coarse @ mag))
    d_chr = np.maximum(0.0, np.diff(e_chr, axis=1, prepend=e_chr[:, :1]))
    e_chr_excess = np.maximum(0.0, e_chr - np.median(e_chr, axis=1, keepdims=True))
    s_mel = float(np.sqrt(np.mean(d_mel ** 2))) + 1e-9
    s_chr = float(np.sqrt(np.mean(d_chr ** 2))) + 1e-9
    s_exc = float(np.sqrt(np.mean(e_chr_excess ** 2))) + 1e-9
    return np.vstack([
        d_mel / s_mel,
        0.5 * d_chr / s_chr,
        0.25 * e_chr_excess / s_exc,
    ]).astype(np.float32)


def _warp_frames(features: np.ndarray, rate: float) -> np.ndarray:
    """Resample frame sequence along time axis for target_t = rate * ref_t."""
    _, n_frames = features.shape
    out_len = max(2, int(round(n_frames * rate)))
    idx = np.arange(out_len, dtype=np.float64) / rate
    i0 = np.clip(np.floor(idx).astype(np.int64), 0, n_frames - 1)
    i1 = np.clip(i0 + 1, 0, n_frames - 1)
    frac = (idx - i0).astype(np.float32)
    return features[:, i0] * (1.0 - frac) + features[:, i1] * frac


def _smooth_time_3tap(features: np.ndarray) -> np.ndarray:
    if features.shape[1] < 3:
        return features.copy()
    out = features.copy()
    out[:, 1:-1] = (
        0.25 * features[:, :-2] + 0.50 * features[:, 1:-1] + 0.25 * features[:, 2:]
    )
    out[:, 0] = 0.75 * features[:, 0] + 0.25 * features[:, 1]
    out[:, -1] = 0.25 * features[:, -2] + 0.75 * features[:, -1]
    return out


def coarse_search(
    ref: np.ndarray,
    target: np.ndarray,
    max_rate_drift: float = DEFAULT_MAX_RATE_DRIFT,
    sr: int = SR,
) -> tuple[float, float, float]:
    """Two-level coarse grid search returning (coarse_score, rate0, offset0)."""
    fs_c = sr / COARSE_HOP
    f_ref = _extract_coarse_features(ref, sr)
    f_tgt = _extract_coarse_features(target, sr)
    f_ref_s = _smooth_time_3tap(f_ref)
    f_tgt_s = _smooth_time_3tap(f_tgt)

    r_act_lo, r_act_hi = active_span(ref, sr)
    u_act_lo, u_act_hi = active_span(target, sr)
    min_act_dur = min(r_act_hi - r_act_lo, u_act_hi - u_act_lo)
    min_ov_s = min(12.0, max(MIN_OVERLAP_S, 0.35 * min_act_dur))
    min_ov = max(2, int(round(min_ov_s * fs_c)))

    len_y = f_tgt.shape[1]
    max_len_x = int(round(f_ref.shape[1] * (1.0 + max_rate_drift))) + 2
    n_fft = next_fast_len(max_len_x + len_y - 1, real=True)

    def prep_target(feat: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        fy = rfft(feat, n=n_fft, axis=1)
        y2 = np.concatenate([[0.0], np.cumsum(np.sum(feat * feat, axis=0, dtype=np.float64))])
        return fy, y2

    def eval_rate(feat_ref: np.ndarray, fy: np.ndarray, y2: np.ndarray,
                  rate: float) -> tuple[float, float]:
        x = _warp_frames(feat_ref, rate)
        len_x = x.shape[1]
        fx = rfft(x, n=n_fft, axis=1)
        cross = np.sum(np.conj(fx) * fy, axis=0)
        cc_full = irfft(cross, n=n_fft).astype(np.float64)
        cc = np.concatenate([cc_full[n_fft - (len_x - 1):], cc_full[:len_y]])
        lags = np.arange(-(len_x - 1), len_y, dtype=np.int64)
        t0 = np.maximum(0, -lags)
        t1 = np.minimum(len_x, len_y - lags)
        ov = t1 - t0
        u0 = np.maximum(0, lags)
        u1 = u0 + ov
        x2 = np.concatenate([[0.0], np.cumsum(np.sum(x * x, axis=0, dtype=np.float64))])
        ex = x2[t1] - x2[t0]
        ey = y2[u1] - y2[u0]
        reg = 0.05 * min(x2[-1], y2[-1]) + 1e-9
        score = cc / np.sqrt((ex + reg) * (ey + reg))
        score[ov < min_ov] = -1.0
        best_i = int(np.argmax(score))
        return float(score[best_i]), float(lags[best_i] / fs_c)

    fy_s, y2_s = prep_target(f_tgt_s)
    # Keep coarse rate step tight enough that edge smear stays <= ~0.12 s.
    step_r = min(0.0025, max(0.0006, 0.24 / max(min_act_dur, 10.0)))
    n_grid = max(21, int(math.ceil(2.0 * max_rate_drift / step_r)) + 1)
    if n_grid % 2 == 0:
        n_grid += 1  # Ensure rate=1.0 is always an exact grid point.
    rates = np.linspace(1.0 - max_rate_drift, 1.0 + max_rate_drift, n_grid)
    cands = []
    for r in rates:
        sc, off = eval_rate(f_ref_s, fy_s, y2_s, float(r))
        cands.append((sc, float(r), off))
    cands.sort(reverse=True)

    fy, y2 = prep_target(f_tgt)
    best = (-1.0, 1.0, 0.0)
    seen: list[float] = []
    half_zoom = step_r * 1.5
    for _, r0, _ in cands:
        if all(abs(r0 - s) > step_r * 0.9 for s in seen):
            seen.append(r0)
            lo_r = max(1.0 - max_rate_drift, r0 - half_zoom)
            hi_r = min(1.0 + max_rate_drift, r0 + half_zoom)
            for r in np.linspace(lo_r, hi_r, 13):
                sc2, off2 = eval_rate(f_ref, fy, y2, float(r))
                if sc2 > best[0]:
                    best = (sc2, float(r), off2)
        if len(seen) >= 3:
            break
    return best


def _ransac_affine(
    pts: list[tuple[float, float, float, float]],
    tol_s: float,
    max_rate_drift: float,
) -> tuple[float, float, list[tuple[float, float, float, float]], np.ndarray] | None:
    """Deterministic pairwise RANSAC + OLS on (t_ref, t_target, corr, psr) points."""
    good = [p for p in pts if p[2] >= MIN_LOCAL_CORR and p[3] >= MIN_LOCAL_PSR]
    if len(good) < 3:
        return None
    ts = np.array([p[0] for p in good], dtype=np.float64)
    us = np.array([p[1] for p in good], dtype=np.float64)
    ws = np.array([p[2] for p in good], dtype=np.float64)
    span_t = float(ts.max() - ts.min())
    if span_t <= 0.5:
        return None
    min_dt = max(0.5, 0.2 * span_t)
    r_min = 1.0 - max_rate_drift - 0.01
    r_max = 1.0 + max_rate_drift + 0.01

    best_inliers = None
    best_key = (-1.0, -1e12)
    n = len(ts)
    for i in range(n):
        for j in range(i + 1, n):
            dt = ts[j] - ts[i]
            if dt < min_dt:
                continue
            rate = (us[j] - us[i]) / dt
            if not (r_min <= rate <= r_max):
                continue
            offset = us[i] - rate * ts[i]
            res = np.abs(us - (offset + rate * ts))
            inliers = res <= tol_s
            count = int(np.sum(inliers))
            if count < 3:
                continue
            key = (float(np.sum(ws[inliers])), -float(np.sum(res[inliers] ** 2)))
            if key > best_key:
                best_key = key
                best_inliers = inliers

    if best_inliers is None or int(np.sum(best_inliers)) < 3:
        return None
    ti, ui = ts[best_inliers], us[best_inliers]
    if float(ti.max() - ti.min()) <= 0.5:
        return None
    t_mean = float(np.mean(ti))
    u_mean = float(np.mean(ui))
    s_tt = float(np.sum((ti - t_mean) ** 2))
    if s_tt <= 1e-9:
        return None
    rate = float(np.sum((ti - t_mean) * (ui - u_mean)) / s_tt)
    offset = u_mean - rate * t_mean
    # Re-evaluate inliers against the OLS line to avoid pair-endpoint bias.
    res_all = np.abs(us - (offset + rate * ts))
    refined_inliers = res_all <= tol_s
    if int(np.sum(refined_inliers)) >= 3:
        ti, ui = ts[refined_inliers], us[refined_inliers]
        t_mean = float(np.mean(ti))
        u_mean = float(np.mean(ui))
        s_tt = float(np.sum((ti - t_mean) ** 2))
        if s_tt > 1e-9:
            rate = float(np.sum((ti - t_mean) * (ui - u_mean)) / s_tt)
            offset = u_mean - rate * t_mean
            best_inliers = refined_inliers
    return offset, rate, good, best_inliers


def match_arrays(
    ref_raw: np.ndarray,
    target_raw: np.ndarray,
    *,
    sr: int = SR,
    max_rate_drift: float = DEFAULT_MAX_RATE_DRIFT,
    min_inlier_ratio: float = DEFAULT_MIN_INLIER_RATIO,
    min_corr: float = DEFAULT_MIN_CORR,
    min_coarse_score: float = DEFAULT_MIN_COARSE_SCORE,
    max_rms_ms: float = DEFAULT_MAX_RMS_MS,
) -> dict:
    """Run full coarse-to-fine affine matching on raw mono arrays."""
    t_start_clock = time.perf_counter()
    ref = active_normalize(ref_raw, "reference audio")
    target = active_normalize(target_raw, "target audio")

    dur_ref = len(ref) / sr
    dur_tgt = len(target) / sr
    if min(dur_ref, dur_tgt) < MIN_OVERLAP_S:
        raise ValueError(
            f"Both audio signals must be at least {MIN_OVERLAP_S:.1f} s "
            f"(got ref={dur_ref:.2f} s, target={dur_tgt:.2f} s)."
        )

    coarse_score, rate0, offset0 = coarse_search(ref, target, max_rate_drift=max_rate_drift, sr=sr)

    # Bound fine analysis strictly to the active musical overlap so pure
    # leading/trailing silence padding does not deflate inlier ratio.
    r_act_lo, r_act_hi = active_span(ref, sr)
    u_act_lo, u_act_hi = active_span(target, sr)
    t_lo = max(r_act_lo, (u_act_lo - offset0) / rate0)
    t_hi = min(r_act_hi, (u_act_hi - offset0) / rate0)
    span = t_hi - t_lo

    def fail_result(reasons: list[str], extra: dict | None = None) -> dict:
        out = {
            "passed": False,
            "failure_reasons": reasons,
            "coarse_score": round(coarse_score, 4),
            "coarse_offset": round(offset0, 6),
            "coarse_rate": round(rate0, 6),
            "ref_duration_s": round(dur_ref, 3),
            "target_duration_s": round(dur_tgt, 3),
            "overlap_span_s": round(max(0.0, span), 3),
            "elapsed_s": round(time.perf_counter() - t_start_clock, 3),
        }
        if extra:
            out.update(extra)
        return out

    if span < MIN_OVERLAP_S:
        return fail_result([f"active overlap too short ({span:.2f} s < {MIN_OVERLAP_S:.1f} s)"])

    hop = FINE_HOP
    fs_f = sr / hop
    margin_s = 1.5
    r_i0 = max(0, int(math.floor((t_lo - margin_s) * sr)))
    r_i1 = min(len(ref), int(math.ceil((t_hi + margin_s) * sr)))
    u_lo = max(0.0, offset0 + rate0 * t_lo - margin_s)
    u_hi = min(dur_tgt, offset0 + rate0 * t_hi + margin_s)
    u_i0 = max(0, int(math.floor(u_lo * sr)))
    u_i1 = min(len(target), int(math.ceil(u_hi * sr)))
    r_t0 = r_i0 / sr
    u_t0 = u_i0 / sr

    _, _, z_ref = stft(
        ref[r_i0:r_i1], fs=sr, nperseg=FINE_N_FFT,
        noverlap=FINE_N_FFT - hop, boundary="zeros", padded=True,
    )
    _, _, z_tgt = stft(
        target[u_i0:u_i1], fs=sr, nperseg=FINE_N_FFT,
        noverlap=FINE_N_FFT - hop, boundary="zeros", padded=True,
    )
    _, _, fb_mel_fine = _filterbanks(sr)
    e_ref = np.log1p(20.0 * (fb_mel_fine @ np.abs(z_ref).astype(np.float32)))
    e_tgt = np.log1p(20.0 * (fb_mel_fine @ np.abs(z_tgt).astype(np.float32)))
    d_tgt = np.maximum(0.0, np.diff(e_tgt, axis=1, prepend=e_tgt[:, :1]))
    d_ref_all = np.maximum(0.0, np.diff(e_ref, axis=1, prepend=e_ref[:, :1]))
    global_rms = float(np.sqrt(np.mean(d_ref_all ** 2))) + 1e-9

    # Strictly disjoint windows (step >= win_s) guarantee statistical
    # independence so a single coincidental chord cannot drive multiple windows.
    win_s = float(np.clip(span / 16.0, 1.5, 4.5))
    if span < 4.0 * win_s:
        win_s = span / 4.0
    n_win = min(36, max(4, int(math.floor(span / win_s))))
    half_w = win_s / 2.0
    max_ref_t = r_t0 + (e_ref.shape[1] - 1) / fs_f

    def measure_windows(
        off_cur: float, rate_cur: float, search_s: float,
    ) -> tuple[list[tuple[float, float, float, float]], int, list[float]]:
        # Scale and floor window half-width in target frames so its reference
        # footprint never exceeds half_w at any rate and stays inside e_ref.
        half_m = max(8, int(math.floor(half_w * rate_cur * fs_f)))
        req_half_ref = (half_m + 0.5) / (fs_f * rate_cur)
        c_lo = max(t_lo + req_half_ref, r_t0 + req_half_ref)
        c_hi = min(t_hi - req_half_ref, max_ref_t - req_half_ref)
        if c_hi <= c_lo:
            half_m = max(8, int(math.floor(0.2 * span * rate_cur * fs_f)))
            req_half_ref = (half_m + 0.5) / (fs_f * rate_cur)
            c_lo = max(t_lo + req_half_ref, r_t0 + req_half_ref)
            c_hi = min(t_hi - req_half_ref, max_ref_t - req_half_ref)
        if c_hi <= c_lo:
            return [], 0, []
        centers = np.linspace(c_lo, c_hi, n_win)
        search_m = int(round(search_s * fs_f))
        m_offsets = np.arange(-half_m, half_m + 1, dtype=np.float64)
        excl = int(round(0.05 * fs_f))
        pts: list[tuple[float, float, float, float]] = []
        n_total = 0
        active_centers: list[float] = []
        for tc in centers:
            t_grid = (tc - r_t0 + m_offsets / (fs_f * rate_cur)) * fs_f
            if t_grid[0] < 0 or t_grid[-1] >= e_ref.shape[1] - 1:
                continue
            n_total += 1
            i0 = np.floor(t_grid).astype(np.int64)
            frac = (t_grid - i0).astype(np.float32)
            # Warp log-mel magnitude BEFORE taking positive flux so both
            # reference and target share the exact same 1-frame difference scale.
            e_w = e_ref[:, i0] * (1.0 - frac) + e_ref[:, i0 + 1] * frac
            d_w = np.maximum(0.0, np.diff(e_w, axis=1, prepend=e_w[:, :1]))
            if float(np.sqrt(np.mean(d_w ** 2))) < 0.25 * global_rms:
                continue
            active_centers.append(float(tc))
            uc = off_cur + rate_cur * tc
            m0 = int(round((uc - u_t0) * fs_f))
            s_lo = max(0, m0 - half_m - search_m)
            s_hi = min(d_tgt.shape[1], m0 + half_m + search_m + 1)
            len_w = d_w.shape[1]
            if s_hi - s_lo < len_w + 4:
                continue
            y_slice = d_tgt[:, s_lo:s_hi]
            len_y = y_slice.shape[1]
            n_fft = next_fast_len(len_y, real=True)
            # Exact per-band zero-mean Pearson correlation (ZNCC): baseline 0
            # on unrelated sparse flux instead of positive cosine floor.
            dw_c = d_w - np.mean(d_w, axis=1, keepdims=True)
            dw_norm = float(np.sqrt(np.sum(dw_c * dw_c, dtype=np.float64)))
            if dw_norm < 1e-9:
                continue
            cc = irfft(
                np.sum(np.conj(rfft(dw_c, n=n_fft, axis=1)) * rfft(y_slice, n=n_fft, axis=1), axis=0),
                n=n_fft,
            )[:len_y - len_w + 1].astype(np.float64)
            y2 = np.concatenate([[0.0], np.cumsum(np.sum(y_slice * y_slice, axis=0, dtype=np.float64))])
            y1 = np.concatenate([
                np.zeros((y_slice.shape[0], 1), dtype=np.float64),
                np.cumsum(y_slice.astype(np.float64), axis=1),
            ], axis=1)
            sum_y2 = y2[len_w:] - y2[:-len_w]
            sum_y1 = y1[:, len_w:] - y1[:, :-len_w]
            var_y = np.maximum(sum_y2 - np.sum(sum_y1 * sum_y1, axis=0) / float(len_w), 1e-12)
            corr = cc / (dw_norm * np.sqrt(var_y))
            k = int(np.argmax(corr))
            peak = float(corr[k])
            bg = corr[np.abs(np.arange(len(corr)) - k) > excl]
            psr = float((peak - np.mean(bg)) / (np.std(bg) + 1e-9)) if len(bg) > 10 else 0.0
            delta = 0.0
            if 0 < k < len(corr) - 1:
                ym, y0, yp = float(corr[k - 1]), float(corr[k]), float(corr[k + 1])
                denom = ym - 2.0 * y0 + yp
                if denom < -1e-12:
                    delta = float(np.clip(0.5 * (ym - yp) / denom, -0.5, 0.5))
            u_meas = u_t0 + (s_lo + k + half_m + delta) / fs_f
            pts.append((float(tc), float(u_meas), peak, psr))
        return pts, n_total, active_centers

    pts1, n_total, active_centers = measure_windows(offset0, rate0, 0.40)
    n_active = len(active_centers)
    fit1 = _ransac_affine(pts1, RANSAC_TOL_PASS1_S, max_rate_drift)
    if fit1 is None:
        return fail_result(
            [f"insufficient consistent local windows ({len(pts1)} measured, {n_active} active)"],
            {"windows_total": n_total, "windows_active": n_active, "windows_inlier": 0},
        )
    off1, rate1, good, inliers = fit1

    # Pass 2 re-centered around (off1, rate1) removes residual coarse smear
    # and enforces tight inlier consistency to catch mid-stream splices.
    pts2, n_total2, active_centers2 = measure_windows(off1, rate1, 0.12)
    fit2 = _ransac_affine(pts2, RANSAC_TOL_PASS2_S, max_rate_drift)
    if fit2 is not None:
        off1, rate1, good, inliers = fit2
        n_total, active_centers = n_total2, active_centers2
        n_active = len(active_centers)

    ts = np.array([p[0] for p in good], dtype=np.float64)
    us = np.array([p[1] for p in good], dtype=np.float64)
    corrs = np.array([p[2] for p in good], dtype=np.float64)
    psrs = np.array([p[3] for p in good], dtype=np.float64)

    ti, ui = ts[inliers], us[inliers]
    n_inliers = int(len(ti))
    inlier_ratio = n_inliers / max(n_active, 1)
    res_inl = ui - (off1 + rate1 * ti)
    rms_res_s = float(np.sqrt(np.mean(res_inl ** 2)))
    max_res_s = float(np.max(np.abs(res_inl)))
    med_res_s = float(np.median(np.abs(res_inl)))

    t_mean = float(np.mean(ti))
    s_tt = float(np.sum((ti - t_mean) ** 2))
    s2 = float(np.sum(res_inl ** 2) / (n_inliers - 2)) if n_inliers > 2 else 0.0
    rate_se = math.sqrt(s2 / s_tt) if s_tt > 1e-12 else 0.0
    offset_se = math.sqrt(s2 * (1.0 / n_inliers + (t_mean ** 2) / s_tt)) if s_tt > 1e-12 else 0.0

    fixed_off = float(np.mean(ui - ti))
    fixed_res = (ui - ti) - fixed_off
    fixed_rms_s = float(np.sqrt(np.mean(fixed_res ** 2)))
    fixed_max_s = float(np.max(np.abs(fixed_res)))

    mean_corr = float(np.mean(corrs[inliers]))
    median_psr = float(np.median(psrs[inliers]))

    # Off-center splice / buffer-drop detection:
    # 1. Coherent shifted outlier cluster in Pass 1's wider +-0.40 s search
    #    catches 20-400 ms cuts even near the start/end of a movement.
    min_cluster_corr = max(SPLICE_CLUSTER_MIN_CORR, min_corr)
    shifted_res = sorted(
        u_m - (off1 + rate1 * tc_m)
        for tc_m, u_m, pk_m, psr_m in pts1
        if pk_m >= min_cluster_corr
        and psr_m >= SPLICE_CLUSTER_MIN_PSR
        and abs(u_m - (off1 + rate1 * tc_m)) > SPLICE_CLUSTER_MIN_SHIFT_S
    )
    best_cluster_count = 0
    best_cluster_shift_ms = 0.0
    for idx_i, r_lo in enumerate(shifted_res):
        idx_j = idx_i
        while idx_j + 1 < len(shifted_res) and shifted_res[idx_j + 1] - r_lo <= SPLICE_CLUSTER_SPREAD_S:
            idx_j += 1
        cluster = shifted_res[idx_i:idx_j + 1]
        if len(cluster) > best_cluster_count:
            best_cluster_count = len(cluster)
            best_cluster_shift_ms = float(np.median(cluster)) * 1000.0

    # 2. Contiguous non-inlier active-window run catches large (>400 ms) cuts
    #    whose shifted section falls outside Pass 1's local search window.
    inlier_t_set = {round(float(t_val), 6) for t_val in ti}
    max_outlier_run = 0
    cur_run = 0
    for tc_act in active_centers:
        if round(tc_act, 6) in inlier_t_set:
            cur_run = 0
        else:
            cur_run += 1
            if cur_run > max_outlier_run:
                max_outlier_run = cur_run

    reasons: list[str] = []
    if coarse_score < min_coarse_score:
        reasons.append(f"weak coarse correlation ({coarse_score:.3f} < {min_coarse_score:.3f})")
    if n_inliers < MIN_INLIERS:
        reasons.append(f"too few inlier windows ({n_inliers} < {MIN_INLIERS})")
    if inlier_ratio < min_inlier_ratio:
        reasons.append(
            f"low inlier ratio ({inlier_ratio:.1%} < {min_inlier_ratio:.1%}; "
            "possible splice, drop, or non-matching recording)"
        )
    if best_cluster_count >= SPLICE_CLUSTER_MIN_WINDOWS:
        reasons.append(
            f"coherent shifted outlier cluster ({best_cluster_count} windows near "
            f"{best_cluster_shift_ms:+.1f} ms; possible off-center splice or buffer drop)"
        )
    if n_active >= 6 and max_outlier_run > MAX_CONTIGUOUS_OUTLIER_RUN:
        reasons.append(
            f"contiguous non-inlier run of {max_outlier_run} active windows "
            "(possible large splice, dropout, or partial corruption)"
        )
    if mean_corr < min_corr:
        reasons.append(f"low mean correlation ({mean_corr:.3f} < {min_corr:.3f})")
    if median_psr < MIN_MEDIAN_PSR:
        reasons.append(f"weak correlation peak sharpness (median PSR {median_psr:.1f} < {MIN_MEDIAN_PSR:.1f})")
    if rms_res_s * 1000.0 > max_rms_ms:
        reasons.append(f"high RMS residual ({rms_res_s * 1000.0:.2f} ms > {max_rms_ms:.2f} ms)")
    if not (1.0 - max_rate_drift - RATE_BOUND_TOL <= rate1 <= 1.0 + max_rate_drift + RATE_BOUND_TOL):
        reasons.append(
            f"fitted rate {rate1:.6f} outside ±{max_rate_drift:.1%} drift bound"
        )

    return {
        "passed": len(reasons) == 0,
        "failure_reasons": reasons,
        "offset": round(off1, 6),
        "rate": round(rate1, 6),
        "offset_std_err_s": round(offset_se, 6),
        "rate_std_err": round(rate_se, 7),
        "rms_residual_s": round(rms_res_s, 6),
        "max_residual_s": round(max_res_s, 6),
        "median_residual_s": round(med_res_s, 6),
        "rms_residual_ms": round(rms_res_s * 1000.0, 3),
        "max_residual_ms": round(max_res_s * 1000.0, 3),
        "median_residual_ms": round(med_res_s * 1000.0, 3),
        "fixed_rate_1_offset": round(fixed_off, 6),
        "fixed_rate_1_rms_residual_s": round(fixed_rms_s, 6),
        "fixed_rate_1_max_residual_s": round(fixed_max_s, 6),
        "fixed_rate_1_rms_residual_ms": round(fixed_rms_s * 1000.0, 3),
        "windows_total": n_total,
        "windows_active": n_active,
        "windows_matched": len(good),
        "windows_inlier": n_inliers,
        "inlier_ratio": round(inlier_ratio, 4),
        "max_outlier_run": max_outlier_run,
        "shifted_outlier_cluster": best_cluster_count,
        "mean_correlation": round(mean_corr, 4),
        "median_psr": round(median_psr, 2),
        "coarse_score": round(coarse_score, 4),
        "ref_duration_s": round(dur_ref, 3),
        "target_duration_s": round(dur_tgt, 3),
        "overlap_span_s": round(span, 3),
        "elapsed_s": round(time.perf_counter() - t_start_clock, 3),
    }


def build_fit_metadata(result: dict) -> dict:
    """Build publication-safe source.fit metadata (seconds, no local paths)."""
    return {
        "method": "audio-xcorr",
        "n": result["windows_inlier"],
        "activeWindows": result["windows_active"],
        "inlierRatio": result["inlier_ratio"],
        "rmsResidual": result["rms_residual_s"],
        "maxResidual": result["max_residual_s"],
        "meanCorrelation": result["mean_correlation"],
        "coarseScore": result["coarse_score"],
        "medianPsr": result["median_psr"],
        "rateStdErr": result["rate_std_err"],
        "fixedRate1Offset": result["fixed_rate_1_offset"],
        "fixedRate1RmsResidual": result["fixed_rate_1_rms_residual_s"],
    }


@contextlib.contextmanager
def _path_lock(target: Path):
    """Advisory inter-process lock for safe concurrent read-modify-replace updates."""
    if fcntl is None:
        yield
        return
    digest = hashlib.sha256(str(target.resolve()).encode("utf-8")).hexdigest()[:24]
    lock_path = Path(tempfile.gettempdir()) / f"webern-match-offset-{digest}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _segments_match_at_sr(seg_a: tuple[float, float], seg_b: tuple[float, float], sr: int = SR) -> bool:
    return (
        round(seg_a[0] * sr) == round(seg_b[0] * sr)
        and round(seg_a[1] * sr) == round(seg_b[1] * sr)
    )


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _synthesize_piano_like(duration_s: float, seed: int, sr: int = SR) -> np.ndarray:
    """Synthesize a sparse, percussive harmonic signal with silences and dynamics."""
    rng = np.random.default_rng(seed)
    n_samples = int(round(duration_s * sr))
    audio = np.zeros(n_samples, dtype=np.float64)
    # Build irregular sparse note onsets with a brief interior pause.
    t = 1.8
    while t < duration_s - 2.0:
        if duration_s * 0.45 < t < duration_s * 0.53:
            t += 0.4
            continue
        n_chord = int(rng.choice([1, 1, 2, 3]))
        pitches = rng.choice(np.arange(36, 92), size=n_chord, replace=False)
        note_dur = float(rng.uniform(0.18, 0.95))
        amp = float(rng.uniform(0.25, 0.95)) / math.sqrt(n_chord)
        i0 = int(round(t * sr))
        count = min(int(round(note_dur * sr)), n_samples - i0)
        if count <= 64:
            break
        tt = np.arange(count, dtype=np.float64) / sr
        env = (1.0 - np.exp(-tt / 0.004)) * np.exp(-tt / (0.28 * note_dur + 0.06))
        for midi in pitches:
            f0 = 440.0 * (2.0 ** ((float(midi) - 69.0) / 12.0))
            wave = np.zeros(count, dtype=np.float64)
            for h, w in ((1, 1.0), (2, 0.55), (3, 0.28), (4, 0.14)):
                if f0 * h < sr * 0.45:
                    phase = float(rng.uniform(0.0, 2.0 * math.pi))
                    wave += w * np.sin(2.0 * math.pi * f0 * h * tt + phase)
            audio[i0:i0 + count] += amp * env * wave
        t += float(rng.uniform(0.22, 1.15))
    peak = float(np.max(np.abs(audio)))
    if peak > 0:
        audio = 0.85 * audio / peak
    return audio.astype(np.float32)


def _warp_audio(
    ref: np.ndarray,
    offset: float,
    rate: float,
    *,
    sr: int = SR,
    clip_ref: tuple[float, float] | None = None,
    pad_before_s: float = 0.0,
    pad_after_s: float = 0.0,
    snr_db: float | None = None,
    invert: bool = False,
    gain: float = 1.0,
    seed: int = 0,
) -> np.ndarray:
    """Create target audio satisfying u = offset + rate * t_ref."""
    dur_ref = len(ref) / sr
    if clip_ref is not None:
        r_lo, r_hi = clip_ref
        u_lo = offset + rate * r_lo
        u_hi = offset + rate * r_hi
        if u_lo < pad_before_s:
            raise ValueError("Synthetic clip_ref falls before target t=0.")
        u_len = int(round((u_hi + pad_after_s) * sr))
    else:
        r_lo, r_hi = 0.0, dur_ref
        u_len = int(round((max(0.0, offset + rate * dur_ref) + pad_after_s) * sr))
    u = np.arange(u_len, dtype=np.float64) / sr
    t = (u - offset) / rate
    valid = (t >= r_lo) & (t < min(r_hi, dur_ref - 1.0 / sr))
    y = np.zeros(u_len, dtype=np.float32)
    y[valid] = np.interp(t[valid] * sr, np.arange(len(ref)), ref).astype(np.float32)
    if invert:
        y = -y
    y *= np.float32(gain)
    if snr_db is not None:
        rng = np.random.default_rng(seed)
        sig_rms = float(np.sqrt(np.mean(y[valid].astype(np.float64) ** 2)))
        noise_rms = sig_rms * (10.0 ** (-snr_db / 20.0))
        y += rng.normal(0.0, noise_rms, size=len(y)).astype(np.float32)
    return y


def run_self_test(print_json: bool = False) -> int:
    """Run known-truth positive warps and negative controls (no external files)."""
    t0 = time.perf_counter()
    ref = _synthesize_piano_like(42.0, seed=1961)
    unrelated = _synthesize_piano_like(40.0, seed=2026)

    cases = []
    # 1. Exact shift (negative offset, rate=1.0)
    tgt1 = _warp_audio(ref, -2.948, 1.0)
    r1 = match_arrays(ref, tgt1)
    err1_off = abs(r1["offset"] - (-2.948)) * 1000.0
    err1_end = abs((r1["offset"] + r1["rate"] * 42.0) - (-2.948 + 42.0)) * 1000.0
    cases.append({
        "name": "negative_offset_unit_rate",
        "ok": r1["passed"] and err1_off <= 1.0 and err1_end <= 1.0,
        "err_offset_ms": round(err1_off, 3),
        "err_end_ms": round(err1_end, 3),
        "result": r1,
    })

    # 2. Positive offset + +1.85% tape-speed drift
    tgt2 = _warp_audio(ref, 3.412, 1.0185)
    r2 = match_arrays(ref, tgt2)
    err2_off = abs(r2["offset"] - 3.412) * 1000.0
    err2_end = abs((r2["offset"] + r2["rate"] * 42.0) - (3.412 + 1.0185 * 42.0)) * 1000.0
    cases.append({
        "name": "positive_offset_slow_tape_drift",
        "ok": r2["passed"] and err2_off <= 1.0 and err2_end <= 1.5,
        "err_offset_ms": round(err2_off, 3),
        "err_end_ms": round(err2_end, 3),
        "result": r2,
    })

    # 3. Fast drift (-3.2%) + 15 dB noise + polarity flip + -26 dB gain
    tgt3 = _warp_audio(ref, -1.735, 0.968, snr_db=15.0, invert=True, gain=0.05, seed=7)
    r3 = match_arrays(ref, tgt3)
    err3_off = abs(r3["offset"] - (-1.735)) * 1000.0
    err3_end = abs((r3["offset"] + r3["rate"] * 42.0) - (-1.735 + 0.968 * 42.0)) * 1000.0
    cases.append({
        "name": "fast_drift_noisy_inverted_quiet",
        "ok": r3["passed"] and err3_off <= 1.5 and err3_end <= 2.0,
        "err_offset_ms": round(err3_off, 3),
        "err_end_ms": round(err3_end, 3),
        "result": r3,
    })

    # 4. Partial 16 s excerpt with silence padding and +0.5% drift
    tgt4 = _warp_audio(
        ref, -8.250, 1.005, clip_ref=(12.0, 28.0), pad_before_s=3.5, pad_after_s=4.0,
    )
    r4 = match_arrays(ref, tgt4)
    err4_lo = abs((r4["offset"] + r4["rate"] * 12.0) - (-8.250 + 1.005 * 12.0)) * 1000.0
    err4_hi = abs((r4["offset"] + r4["rate"] * 28.0) - (-8.250 + 1.005 * 28.0)) * 1000.0
    cases.append({
        "name": "partial_excerpt_silence_padded",
        "ok": r4["passed"] and err4_lo <= 1.5 and err4_hi <= 1.5,
        "err_lo_ms": round(err4_lo, 3),
        "err_hi_ms": round(err4_hi, 3),
        "result": r4,
    })

    # 5. Negative control: unrelated signal must fail
    r5 = match_arrays(ref, unrelated)
    cases.append({
        "name": "reject_unrelated_audio",
        "ok": not r5["passed"],
        "result": r5,
    })

    # 6. Negative control: mid-stream 150 ms splice must fail
    mid = len(ref) // 2
    spliced = np.concatenate([ref[:mid], ref[mid + int(round(0.15 * SR)):]])
    r6 = match_arrays(ref, spliced)
    cases.append({
        "name": "reject_midstream_splice",
        "ok": not r6["passed"],
        "result": r6,
    })

    # 7. Negative control: off-center (25%) 150 ms splice must fail
    quarter = len(ref) // 4
    spliced_q = np.concatenate([ref[:quarter], ref[quarter + int(round(0.15 * SR)):]])
    r7 = match_arrays(ref, spliced_q)
    cases.append({
        "name": "reject_offcenter_splice",
        "ok": not r7["passed"],
        "result": r7,
    })

    passed = all(c["ok"] for c in cases)
    summary = {
        "passed": passed,
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "cases": cases,
    }
    if print_json:
        print(json.dumps(summary, indent=2, ensure_ascii=False, allow_nan=False))
    else:
        for c in cases:
            status = "PASS" if c["ok"] else "FAIL"
            r = c["result"]
            if "err_offset_ms" in c:
                detail = (
                    f"err_off={c['err_offset_ms']:.3f} ms, err_end={c['err_end_ms']:.3f} ms, "
                    f"rms={r['rms_residual_ms']:.3f} ms, inl={r['windows_inlier']}/{r['windows_active']}"
                )
            elif "err_lo_ms" in c:
                detail = (
                    f"err_lo={c['err_lo_ms']:.3f} ms, err_hi={c['err_hi_ms']:.3f} ms, "
                    f"rms={r['rms_residual_ms']:.3f} ms, inl={r['windows_inlier']}/{r['windows_active']}"
                )
            else:
                detail = "; ".join(r.get("failure_reasons", [])) or "unexpectedly passed"
            print(f"{status}  {c['name']}: {detail}")
        print(f"Self-test {'PASS' if passed else 'FAIL'} ({summary['elapsed_s']:.2f} s)")
    return 0 if passed else 1


def _load_recording_json(path: Path, movement: str, source_index: int) -> tuple[dict, dict, tuple[float, float] | None]:
    if not path.is_file():
        raise FileNotFoundError(f"Recording JSON not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("movements"), dict):
        raise ValueError(f"Invalid recording JSON structure in {path}: missing 'movements' object.")
    if movement not in data["movements"]:
        avail = ", ".join(sorted(data["movements"]))
        raise ValueError(f"Movement '{movement}' not found in {path} (available: {avail}).")
    mvt = data["movements"][movement]
    sources = mvt.get("sources") if isinstance(mvt, dict) else None
    if not isinstance(sources, list) or not sources:
        raise ValueError(f"Movement '{movement}' in {path} has no 'sources' list.")
    if not (0 <= source_index < len(sources)) or not isinstance(sources[source_index], dict):
        raise ValueError(
            f"--source-index {source_index} out of range for movement '{movement}' "
            f"(found {len(sources)} source entries)."
        )
    ref_segment = None
    ref_obj = data.get("reference")
    if isinstance(ref_obj, dict) and "movements" in ref_obj:
        ref_mvts = ref_obj["movements"]
        if not isinstance(ref_mvts, dict) or movement not in ref_mvts:
            raise ValueError(
                f"reference.movements in {path} does not define bounds for movement '{movement}'."
            )
        bounds = ref_mvts[movement]
        if (not isinstance(bounds, list) or len(bounds) != 2
                or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in bounds)
                or bounds[0] < 0 or bounds[1] <= bounds[0]):
            raise ValueError(f"Invalid reference.movements['{movement}'] bounds in {path}: {bounds!r}")
        ref_segment = (float(bounds[0]), float(bounds[1]))
    return data, sources[source_index], ref_segment


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Match affine (offset, rate) between a local reference audio and target audio.",
    )
    parser.add_argument("--ref", type=Path, help="Local reference audio file (decoded via ffmpeg)")
    parser.add_argument("--target", type=Path, help="Local target audio file (decoded via ffmpeg)")
    parser.add_argument(
        "--segment", nargs=2, type=float, metavar=("START", "END"),
        help="Optional reference slice in seconds (default: from --json reference.movements or full ref)",
    )
    parser.add_argument("--json", dest="json_path", type=Path, help="Optional recording JSON to inspect or update")
    parser.add_argument("--movement", help="Movement key in --json (e.g. I, II, III)")
    parser.add_argument("--source-index", type=int, default=0, help="Source index inside movement.sources (default: 0)")
    write_group = parser.add_mutually_exclusive_group()
    write_group.add_argument("--write", action="store_true", help="Update --json in place with matched offset/rate/fit")
    write_group.add_argument("--out", type=Path, help="Write updated copy of --json to PATH")
    parser.add_argument(
        "--max-rate-drift", type=float, default=DEFAULT_MAX_RATE_DRIFT,
        help=f"Maximum allowed fractional speed drift (default: {DEFAULT_MAX_RATE_DRIFT})",
    )
    parser.add_argument(
        "--min-inlier-ratio", type=float, default=DEFAULT_MIN_INLIER_RATIO,
        help=f"Minimum inlier window fraction to accept match (default: {DEFAULT_MIN_INLIER_RATIO})",
    )
    parser.add_argument(
        "--min-corr", type=float, default=DEFAULT_MIN_CORR,
        help=f"Minimum mean inlier correlation to accept match (default: {DEFAULT_MIN_CORR})",
    )
    parser.add_argument(
        "--min-coarse-score", type=float, default=DEFAULT_MIN_COARSE_SCORE,
        help=f"Minimum coarse envelope score to accept match (default: {DEFAULT_MIN_COARSE_SCORE})",
    )
    parser.add_argument(
        "--max-rms-ms", type=float, default=DEFAULT_MAX_RMS_MS,
        help=f"Maximum inlier RMS residual in ms to accept match (default: {DEFAULT_MAX_RMS_MS})",
    )
    parser.add_argument("--print-json", action="store_true", help="Emit machine-readable JSON result to stdout")
    parser.add_argument("--self-test", action="store_true", help="Run synthetic known-truth self-test and exit")
    args = parser.parse_args(argv)

    if args.self_test:
        if any(x is not None for x in (args.ref, args.target, args.segment, args.json_path, args.movement, args.out)) or args.write:
            parser.error("--self-test cannot be combined with audio or JSON options.")
        return run_self_test(print_json=args.print_json)

    if args.ref is None or args.target is None:
        parser.error("--ref and --target are required unless --self-test is used.")
    if not (0.0 < args.max_rate_drift <= 0.25):
        parser.error("--max-rate-drift must be in (0, 0.25].")
    if not (0.0 < args.min_inlier_ratio <= 1.0):
        parser.error("--min-inlier-ratio must be in (0, 1.0].")
    if not (0.0 < args.min_corr < 1.0):
        parser.error("--min-corr must be in (0, 1.0).")
    if not (0.0 <= args.min_coarse_score < 1.0):
        parser.error("--min-coarse-score must be in [0, 1.0).")
    if not (args.max_rms_ms > 0.0 and math.isfinite(args.max_rms_ms)):
        parser.error("--max-rms-ms must be positive and finite.")
    ref_resolved = args.ref.resolve()
    target_resolved = args.target.resolve()
    if args.json_path is not None:
        if not args.movement:
            parser.error("--movement is required when --json is provided.")
        if args.source_index < 0:
            parser.error("--source-index must be >= 0.")
        json_resolved = args.json_path.resolve()
        if json_resolved in (ref_resolved, target_resolved):
            parser.error("--json must not resolve to an audio input path.")
        if args.out is not None:
            out_resolved = args.out.resolve()
            if out_resolved == json_resolved:
                parser.error("--out matches --json; pass --write to update in place.")
            if out_resolved in (ref_resolved, target_resolved):
                parser.error("--out must not overwrite --ref or --target.")
    else:
        if args.movement is not None or args.write or args.out is not None or args.source_index != 0:
            parser.error("--movement, --source-index, --write, and --out require --json.")

    rec_data = None
    existing_source = None
    json_segment: tuple[float, float] | None = None
    segment: tuple[float, float] | None = tuple(args.segment) if args.segment is not None else None

    if args.json_path is not None:
        rec_data, existing_source, json_segment = _load_recording_json(
            args.json_path, args.movement, args.source_index,
        )
        if segment is None:
            segment = json_segment
        elif json_segment is not None:
            if not _segments_match_at_sr(segment, json_segment):
                raise ValueError(
                    f"--segment [{segment[0]}, {segment[1]}] disagrees with "
                    f"reference.movements['{args.movement}'] [{json_segment[0]}, {json_segment[1]}] "
                    f"in {args.json_path}; anchors are relative to reference.movements."
                )
            segment = json_segment

    ref_full = decode_audio(args.ref)
    ref_audio = slice_segment(ref_full, segment)
    target_audio = decode_audio(args.target)

    result = match_arrays(
        ref_audio,
        target_audio,
        max_rate_drift=args.max_rate_drift,
        min_inlier_ratio=args.min_inlier_ratio,
        min_corr=args.min_corr,
        min_coarse_score=args.min_coarse_score,
        max_rms_ms=args.max_rms_ms,
    )
    if segment is not None:
        result["segment_s"] = [round(segment[0], 3), round(segment[1], 3)]

    if existing_source is not None:
        prev_off = existing_source.get("offset")
        prev_rate = existing_source.get("rate")
        result["existing_source"] = {
            "movement": args.movement,
            "source_index": args.source_index,
            "type": existing_source.get("type"),
            "id": existing_source.get("id"),
            "offset": prev_off,
            "rate": prev_rate,
        }
        if (result["passed"]
                and isinstance(prev_off, (int, float)) and not isinstance(prev_off, bool)
                and isinstance(prev_rate, (int, float)) and not isinstance(prev_rate, bool)):
            result["delta_from_existing"] = {
                "offset_ms": round((result["offset"] - float(prev_off)) * 1000.0, 3),
                "rate_ppm": round((result["rate"] - float(prev_rate)) * 1e6, 2),
            }

    written_path: Path | None = None
    if result["passed"] and (args.write or args.out is not None):
        assert rec_data is not None
        assert args.json_path is not None
        written_path = args.json_path if args.write else args.out
        assert written_path is not None
        with _path_lock(written_path):
            if args.write:
                latest_data, _, latest_segment = _load_recording_json(
                    args.json_path, args.movement, args.source_index,
                )
                if (latest_segment is None) != (json_segment is None) or (
                    latest_segment is not None
                    and json_segment is not None
                    and not _segments_match_at_sr(latest_segment, json_segment)
                ):
                    raise ValueError(
                        f"reference.movements['{args.movement}'] in {args.json_path} "
                        "changed concurrently during matching; aborting write."
                    )
                updated = copy.deepcopy(latest_data)
            else:
                updated = copy.deepcopy(rec_data)
            target_source = updated["movements"][args.movement]["sources"][args.source_index]
            target_source["offset"] = result["offset"]
            target_source["rate"] = result["rate"]
            target_source["fit"] = build_fit_metadata(result)
            _atomic_write_json(written_path, updated)
        result["written_json"] = str(written_path)

    if args.print_json:
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    else:
        if result["passed"]:
            seg_note = f" (segment {segment[0]:.2f}–{segment[1]:.2f} s)" if segment else ""
            print(f"Match PASS{seg_note} in {result['elapsed_s']:.2f} s")
            print(f"  offset: {result['offset']:+.6f} s (±{result['offset_std_err_s'] * 1000.0:.3f} ms)")
            print(f"  rate:   {result['rate']:.6f} (±{result['rate_std_err'] * 1e6:.2f} ppm)")
            print(
                f"  fit:    rms={result['rms_residual_ms']:.3f} ms, "
                f"max={result['max_residual_ms']:.3f} ms, "
                f"inliers={result['windows_inlier']}/{result['windows_active']} "
                f"({result['inlier_ratio']:.1%}), corr={result['mean_correlation']:.3f}, "
                f"median PSR={result['median_psr']:.1f}"
            )
            print(
                f"  rate=1: offset={result['fixed_rate_1_offset']:+.6f} s, "
                f"rms={result['fixed_rate_1_rms_residual_ms']:.3f} ms"
            )
            if "delta_from_existing" in result:
                d = result["delta_from_existing"]
                print(
                    f"  vs JSON [{args.movement}][{args.source_index}]: "
                    f"Δoffset={d['offset_ms']:+.3f} ms, Δrate={d['rate_ppm']:+.2f} ppm"
                )
            if written_path is not None:
                print(f"  wrote:  {written_path}")
        else:
            print(f"Match FAIL in {result['elapsed_s']:.2f} s", file=sys.stderr)
            for reason in result["failure_reasons"]:
                print(f"  - {reason}", file=sys.stderr)
            if "windows_inlier" in result:
                print(
                    f"  diagnostics: coarse={result.get('coarse_score')}, "
                    f"inliers={result.get('windows_inlier')}/{result.get('windows_active')}, "
                    f"corr={result.get('mean_correlation')}, rms_ms={result.get('rms_residual_ms')}",
                    file=sys.stderr,
                )

    return 0 if result["passed"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1) from None
