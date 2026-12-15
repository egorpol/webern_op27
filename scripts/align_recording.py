#!/usr/bin/env python3
"""Probe offline bar alignment for Loriod's 1961 Webern Op. 27 recording.

Use Verovio 6.4.1's expanded MIDI and measure time map, and compare symbolic
MIDI features (A) with the viewer's piano samples rendered to audio (B).
Both use synctoolbox chroma + DLNCO multi-resolution DTW. Bar lines are
interpolated between aligned *note onsets*, including bars beginning in rests.
The opening rest is extrapolated at the local performed rate.

Run with the separate alignment venv, Python -I, and no network:
    NUMBA_CACHE_DIR=validation/runs/.numba-cache MPLCONFIGDIR=validation/runs/.mpl \
        /path/to/venv/bin/python -I scripts/align_recording.py --self-test
    /path/to/venv/bin/python -I scripts/align_recording.py \
        --reference sources/recordings/loriod-1961.mp3 \
        --out validation/runs/audio-sync-2026-11-15

The synthetic test saves a fingerprinted result under validation/runs/ for the
real-data report. If missing or stale, the real run performs the test itself.
No audio or timing output is intended for publication before listening checks.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

STARTED = time.perf_counter()
REPO = Path(__file__).resolve().parents[1]
RUNS = REPO / "validation" / "runs"
# Set these before importing numba/matplotlib, including when invoked without env.
os.environ.setdefault("NUMBA_CACHE_DIR", str(RUNS / ".numba-cache"))
os.environ.setdefault("MPLCONFIGDIR", str(RUNS / ".mpl"))
Path(os.environ["NUMBA_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
Path(os.environ["MPLCONFIGDIR"]).mkdir(parents=True, exist_ok=True)

import librosa
import mido
import numpy as np
import pandas as pd
from scipy.interpolate import interp1d
from scipy.signal import find_peaks
import soundfile as sf
import verovio
from synctoolbox.dtw.mrmsdtw import sync_via_mrmsdtw
from synctoolbox.feature.chroma import pitch_to_chroma
from synctoolbox.feature.csv_tools import df_to_pitch_features, df_to_pitch_onset_features
from synctoolbox.feature.dlnco import pitch_onset_features_to_DLNCO
from synctoolbox.feature.pitch import audio_to_pitch_features
from synctoolbox.feature.pitch_onset import audio_to_pitch_onset_features

MOVEMENTS = ("I", "II", "III")
COUNTS = {"I": 54, "II": 45, "III": 66}
REFERENCE_SHA256 = "30a5873008c3af53cd2fb2ec8c45c4e4eebbefc782aa1841e57492cc4ff9a1e8"
SAMPLE_SRI = "Oe49rvfDnHMSSNlo8V6a4XyotASwNvpbHFgo0IOcyk8OFIXv8byikUYK2I3ONEfa"
SR = 22050
WAV_SR = 44100
RATE = 50
PACKAGES = ("synctoolbox", "librosa", "numba", "numpy", "scipy", "soundfile",
            "mido", "pandas", "verovio")
PARAMETERS = {"feature_rate_hz": RATE, "chroma_log_gamma": 100,
              "dtw_alpha": 0.5, "threshold_rec": 10000,
              "endpoint_padding_s": 0.3, "proxy_radius_s": 0.05,
              "pitch_peak_coincidence_s": 0.03,
              "long_interval_factor": 2.0, "attack_support_s": 0.06,
              "silence_db": -30, "silence_min_s": 1.5,
              "librosa_onset_hop": 512, "opening_rate_intervals": 6,
              "refinement_hop": 128, "micro_snap_s": 0.075, "refinement_search_s": 1.5,
              "pitch_support_threshold": 0.25,
              "attack_foot_fraction": 0.15, "attack_foot_frames": 5,
              "dmag_after_frames": 10, "dmag_before_frames": 8,
              "harmonic2_flux_weight": 0.45, "harmonic3_flux_weight": 0.20,
              "harmonic2_dmag_weight": 0.35,
              "sustain_gate_floor": 0.12, "sustain_gate_scale": 0.35,
              "repeated_pitch_window_s": 0.50, "max_candidates_per_onset": 45,
              "primary_dtw_distance_weight": 0.55,
              "departure_cost_per_s": 0.55, "repeated_departure_cost_per_s": 1.6,
              "tempo_jump_cost": 0.45, "compression_penalty": 0.90,
              "compression_slack": 0.35,
              "sensitive_onset_hop": 256, "sensitive_onset_delta": 0.02,
              "sensitive_onset_wait": 4}


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def log(message: str) -> None:
    print(message, flush=True)


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def versions() -> dict:
    result = {name: importlib.metadata.version(name) for name in PACKAGES}
    if result["verovio"] != "6.4.1":
        raise ValueError(f"Verovio must be 6.4.1, found {result['verovio']}")
    result["python"] = sys.version.split()[0]
    result["ffmpeg"] = subprocess.check_output(
        ["ffmpeg", "-version"], text=True).splitlines()[0]
    result["libsndfile"] = sf.__libsndfile_version__
    return result


def load_scores() -> dict:
    scores = {}
    for movement in MOVEMENTS:
        path = REPO / "mei" / f"webern-op27-{movement}.mei"
        toolkit = verovio.toolkit()
        if toolkit.getVersion().split("-")[0] != "6.4.1":
            raise ValueError("Verovio toolkit does not match 6.4.1")
        toolkit.setOptions({"expandNever": False})
        if not toolkit.loadFile(str(path)):
            raise ValueError(f"Cannot load {path}")
        timemap = toolkit.renderToTimemap({"includeMeasures": True})
        labels = {node.get("{http://www.w3.org/XML/1998/namespace}id"): node.get("n")
                  for node in ET.parse(path).iter("{http://www.music-encoding.org/ns/mei}measure")}
        bars = []
        for event in timemap:
            if "measureOn" not in event:
                continue
            match = re.fullmatch(r"(.+?)(?:-rend(\d+))?", event["measureOn"])
            measure, repeat = match.groups()
            bars.append({"measure": measure, "pass": int(repeat or 1),
                         "label": labels[measure] + (f" ({repeat})" if repeat else ""),
                         "score_t": event["tstamp"] / 1000,
                         "downbeat_sounds": bool(event.get("on"))})
        midi = mido.MidiFile(file=io.BytesIO(base64.b64decode(toolkit.renderToMIDI())))
        now, active, notes = 0.0, {}, []
        for message in midi:
            now += message.time
            if message.type not in ("note_on", "note_off"):
                continue
            key = (message.channel, message.note)
            if message.type == "note_on" and message.velocity:
                active.setdefault(key, []).append((now, message.velocity))
            elif active.get(key):
                start, velocity = active[key].pop(0)
                notes.append([start, now - start, message.note, velocity, "piano"])
        if active and any(active.values()):
            raise ValueError(f"Unreleased MIDI notes in {movement}")
        df = pd.DataFrame(notes, columns=["start", "duration", "pitch", "velocity", "instrument"])
        df = df.sort_values(["start", "pitch"]).reset_index(drop=True)
        # MIDI floating point sums differ by ulps; the timemap itself rounds to ms.
        df["start"] = df["start"].round(7)
        onset_times = np.unique(df.start.to_numpy())
        for bar in bars:
            bar["downbeat_attack"] = bool(np.min(abs(onset_times - bar["score_t"])) < 0.001)
        if len(bars) != COUNTS[movement]:
            raise ValueError(f"{movement}: expected {COUNTS[movement]} bars, got {len(bars)}")
        scores[movement] = {"bars": bars, "notes": df, "onsets": onset_times,
                            "end": timemap[-1]["tstamp"] / 1000, "sha256": sha256(path)}
        log(f"{movement}: {len(bars)} played bars, {len(df)} notes, "
            f"{sum(not b['downbeat_sounds'] for b in bars)} silent downbeats")
    return scores


def load_samples(path: Path) -> dict:
    data = path.read_bytes()
    if base64.b64encode(hashlib.sha384(data).digest()).decode() != SAMPLE_SRI:
        raise ValueError("Piano sample SRI differs from site/viewer.js")
    # Parse only quoted key/data pairs, never execute downloaded JavaScript.
    match = re.search(r"MIDI\.Soundfont\.acoustic_grand_piano\s*=\s*\{(.*?)\}\s*;?\s*$",
                      data.decode(), re.S)
    if not match:
        raise ValueError("Unrecognised piano sample object")
    pattern = r'"([A-G](?:b|#)?[0-8])"\s*:\s*"data:audio/mp3;base64,([A-Za-z0-9+/=]+)"\s*,?'
    pairs = re.findall(pattern, match[1])
    if re.sub(pattern, "", match[1]).strip() or len(pairs) != 88:
        raise ValueError("Expected exactly 88 piano samples")
    samples = {}
    for key, encoded in pairs:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-ac", "1",
                              "-ar", str(SR), "-f", "f32le", "pipe:1"],
                             input=base64.b64decode(encoded, validate=True),
                             capture_output=True, check=True).stdout
        samples[librosa.note_to_midi(key)] = np.frombuffer(raw, dtype="<f4").copy()
    if set(samples) != set(range(21, 109)):
        raise ValueError("Piano keys are not A0–C8")
    return samples


def render(score: dict, samples: dict, warp=None) -> np.ndarray:
    """Mix original-pitch samples with note velocity and a 10 ms release."""
    if warp is None:
        warp = lambda t: np.asarray(t)
    audio = np.zeros(int(np.ceil((float(warp(score["end"])) + 3) * SR)))
    for note in score["notes"].itertuples():
        start = float(warp(note.start))
        duration = float(warp(note.start + note.duration)) - start
        sample = samples[note.pitch]
        count = min(len(sample), max(1, round((duration + 0.01) * SR)))
        voice = sample[:count].astype(float) * note.velocity / 127
        release = min(count, round(0.01 * SR))
        voice[-release:] *= np.linspace(1, 0, release)
        first = round(start * SR)
        audio[first:first + count] += voice
    peak = np.max(abs(audio))
    return audio / max(1, peak / 0.9)


def make_features(score=None, audio=None) -> dict:
    if audio is None:
        df = score["notes"].copy()
        pitch = df_to_pitch_features(df, feature_rate=RATE)
        peaks = df_to_pitch_onset_features(df)
        # csv_tools pads to 1000 peaks; discard the zero-magnitude padding.
        peaks = {p: values[:, values[1] > 0] for p, values in peaks.items()}
        tuning = 0
        detected = score["onsets"]
    else:
        tuning = int(round(100 * librosa.estimate_tuning(y=audio, sr=SR)))
        detected = librosa.onset.onset_detect(y=audio, sr=SR,
                                             hop_length=PARAMETERS["librosa_onset_hop"], units="time")
        with contextlib.redirect_stdout(io.StringIO()):
            pitch = audio_to_pitch_features(audio, Fs=SR, feature_rate=RATE, tuning_offset=tuning)
            peaks = audio_to_pitch_onset_features(audio, Fs=SR, tuning_offset=tuning)
    # Discard out-of-range onset estimates at the audio edges before DLNCO.
    peaks = {p: values[:, (values[0] >= 0) & (values[0] * RATE / 1000 < pitch.shape[1] - 0.5)]
             for p, values in peaks.items()}
    chroma = pitch_to_chroma(np.log1p(PARAMETERS["chroma_log_gamma"] * pitch))
    dlnco = pitch_onset_features_to_DLNCO(peaks, pitch.shape[1], feature_rate=RATE)
    return {"chroma": chroma, "dlnco": dlnco, "peaks": peaks,
            "tuning_cents": tuning, "detected_onsets": detected}


def nearest_distance(times: np.ndarray, onsets: np.ndarray) -> np.ndarray:
    if not len(onsets):
        raise ValueError("No detected audio onsets")
    idx = np.searchsorted(onsets, times)
    return np.minimum(abs(times - onsets[np.maximum(0, idx - 1)]),
                      abs(times - onsets[np.minimum(len(onsets) - 1, idx)]))


def monotone(times: np.ndarray) -> np.ndarray:
    """Remove DTW plateaus with sub-frame separation; report these repairs."""
    result = times.copy()
    for index in range(1, len(result)):
        result[index] = max(result[index], result[index - 1] + 0.002)
    return result


def refine_attacks(score: dict, mapped: np.ndarray, target: dict) -> tuple[np.ndarray, np.ndarray]:
    """Resolve a sustained DLNCO tail versus a new attack, using exact pitches.

    Search between neighboring DTW note correspondences. A long pause can
    otherwise leave the score attack on the preceding note's decaying chroma.
    This uses filterbank pitch peaks, not the independent proxy onset detector.
    """
    result = mapped.copy()
    radius = PARAMETERS["pitch_peak_coincidence_s"]
    score_onsets = score["onsets"]
    interval_ratios = np.diff(mapped) / np.diff(score_onsets)
    for i, onset in enumerate(score["onsets"]):
        if i == 0 or i + 1 == len(mapped):
            continue
        local_rate = np.median(interval_ratios[max(0, i - 6):i + 6])
        span_ratio = (mapped[i + 1] - mapped[i - 1]) / (score_onsets[i + 1] - score_onsets[i - 1])
        if span_ratio <= PARAMETERS["long_interval_factor"] * local_rate:
            continue
        lower = mapped[i - 1] + 0.02
        upper = mapped[i + 1] - 0.02
        pitches = score["notes"].loc[abs(score["notes"].start - onset) < 0.00001, "pitch"].unique()
        peaks = [target["peaks"].get(int(p), np.empty((2, 0))) for p in pitches]
        candidates = np.unique(np.concatenate([v[0] / 1000 for v in peaks]))
        candidates = candidates[(candidates > lower) & (candidates < upper)]
        if not len(candidates):
            continue
        strengths = np.zeros(len(candidates))
        for values in peaks:
            for j, candidate in enumerate(candidates):
                close = abs(values[0] / 1000 - candidate) <= radius
                if np.any(close):
                    strengths[j] += np.log1p(10000 * np.max(values[1, close]))
        # Resolve equal evidence by proximity to DTW, rather than sample order.
        strengths -= 0.001 * abs(candidates - mapped[i])
        close = abs(candidates - mapped[i]) <= PARAMETERS["attack_support_s"]
        if np.any(close) and np.max(strengths[close]) >= 0.5 * np.max(strengths):
            continue
        result[i] = candidates[np.argmax(strengths)]
    repaired = monotone(result)
    return repaired, abs(repaired - result) > 0.0001


def align(score: dict, source: dict, target: dict) -> dict:
    # Closed DTW must not pin musical onsets to either segment endpoint. Trim
    # to the active onset span with equal padding (including synthetic padding
    # if the first MIDI note is at zero). No bar time is taken from these ends.
    padding = round(PARAMETERS["endpoint_padding_s"] * RATE)
    source_start = round(score["onsets"][0] * RATE) - padding
    source_end = round(score["onsets"][-1] * RATE) + padding
    target_start = round(target["detected_onsets"][0] * RATE) - padding
    target_end = round(target["detected_onsets"][-1] * RATE) + padding

    def crop(feature, start, end):
        padded = np.pad(feature, ((0, 0), (max(0, -start), max(0, end + 1 - feature.shape[1]))))
        return padded[:, max(0, start):end + 1 + max(0, -start)]

    path = sync_via_mrmsdtw(crop(source["chroma"], source_start, source_end),
                           crop(target["chroma"], target_start, target_end),
                           crop(source["dlnco"], source_start, source_end),
                           crop(target["dlnco"], target_start, target_end), input_feature_rate=RATE,
                           threshold_rec=PARAMETERS["threshold_rec"],
                           alpha=PARAMETERS["dtw_alpha"])
    path += np.array([[source_start], [target_start]])
    # Keep only note-on correspondences. Never interpolate from path (0, 0):
    # the closed DTW endpoint belongs to leading silence, not the first bar.
    onset_times = score["onsets"]
    mapped = []
    for onset in onset_times:
        frame = round(onset * RATE)
        values = path[1, abs(path[0] - frame) <= 1]
        candidates = np.unique(values[(values >= 0) & (values < target["dlnco"].shape[1])]).astype(int)
        pitches = score["notes"].loc[abs(score["notes"].start - onset) < 0.00001, "pitch"].to_numpy()
        expected = np.bincount(pitches % 12, minlength=12).astype(float)
        expected /= np.linalg.norm(expected)
        # Pick the strongest matching attack on this part of the DTW path,
        # rather than the middle of a horizontal run through a pause.
        evidence = expected @ target["dlnco"][:, candidates]
        best = candidates[np.argmax(evidence)]
        mapped.append(float(best) / RATE)
    raw_mapped = np.array(mapped)
    mapped = monotone(raw_mapped)
    note_repairs = abs(mapped - raw_mapped) > 0.0001
    mapped, refinement_repairs = refine_attacks(score, mapped, target)
    note_repairs |= refinement_repairs
    return {**interpolate_bars(score, mapped), "note_times": mapped, "note_repairs": note_repairs}


def interpolate_bars(score: dict, mapped: np.ndarray) -> dict:
    onset_times = score["onsets"]
    bar_times = np.array([bar["score_t"] for bar in score["bars"]])
    interpolation = interp1d(onset_times, mapped, fill_value="extrapolate")
    bars = interpolation(bar_times)
    # Robust local slope avoids one noisy pair setting the opening-rest tempo.
    n = min(PARAMETERS["opening_rate_intervals"], len(mapped) - 1)
    slope = np.median(np.diff(mapped[:n + 1]) / np.diff(onset_times[:n + 1]))
    before = bar_times < onset_times[0]
    bars[before] = mapped[0] + (bar_times[before] - onset_times[0]) * slope
    original = bars.copy()
    bars = monotone(bars)
    return {"bars": bars, "unclipped_opening_t": float(bars[0]),
            "bar_repairs": abs(original - bars) > 0.0001,
            "end": float(interpolation(score["end"])), "opening_rate": float(slope)}


def positive_percentile_normalize(values: np.ndarray) -> np.ndarray:
    positive = values[values > 0]
    return values / np.percentile(positive, 95) if positive.size else values


def refine_onsets(score: dict, audio: np.ndarray, primary: dict, secondary: dict,
                  tuning_cents: int) -> dict:
    """Find a monotone sequence of supported exact-pitch attack feet via 88-key CQT Viterbi DP."""
    hop = PARAMETERS["refinement_hop"]
    frame_s = hop / SR
    cqt = librosa.cqt(audio, sr=SR, hop_length=hop, fmin=librosa.midi_to_hz(21),
                      n_bins=88, bins_per_octave=12, tuning=tuning_cents / 100)
    magnitude = np.log1p(100 * abs(cqt))
    flux = np.maximum(0.0, np.diff(magnitude, axis=1, prepend=magnitude[:, :1]))
    dC_norm = positive_percentile_normalize(np.array([
        np.convolve(key, [0.25, 0.5, 0.25], mode="same") for key in flux]))
    # Sustained magnitude rise distinguishes true piano attacks from brief hammer bleed.
    n_mag = magnitude.shape[1]
    csum = np.concatenate([np.zeros((88, 1)), np.cumsum(magnitude, axis=1)], axis=1)
    idx = np.arange(n_mag)
    a0 = np.clip(idx + 1, 0, n_mag)
    a1 = np.clip(idx + 1 + PARAMETERS["dmag_after_frames"], 1, n_mag)
    b0 = np.clip(idx - PARAMETERS["dmag_before_frames"], 0, max(1, n_mag - 1))
    b1 = np.clip(idx - 1, 1, n_mag)
    mean_after = (csum[:, a1] - csum[:, a0]) / np.maximum(1, a1 - a0)
    mean_before = (csum[:, b1] - csum[:, b0]) / np.maximum(1, b1 - b0)
    dMag_norm = positive_percentile_normalize(np.maximum(0.0, mean_after - mean_before))
    bg_flux = np.percentile(dC_norm, 80, axis=0)
    oenv = positive_percentile_normalize(librosa.onset.onset_strength(y=audio, sr=SR, hop_length=hop))
    n_frames = min(dC_norm.shape[1], len(oenv))
    dC_norm = dC_norm[:, :n_frames]
    dMag_norm = dMag_norm[:, :n_frames]
    bg_flux = bg_flux[:n_frames]
    frame_times = np.arange(n_frames) * frame_s
    b_curve = 0.45 + 0.55 * np.minimum(oenv[:n_frames], 2.0)

    dtw, alternate = primary["note_times"], secondary["note_times"]
    score_onsets = score["onsets"]
    med_rate = float(np.median(np.diff(dtw) / np.diff(score_onsets))) if len(dtw) > 1 else 1.0
    micro = PARAMETERS["micro_snap_s"]
    search_s = PARAMETERS["refinement_search_s"]
    h2_f = PARAMETERS["harmonic2_flux_weight"]
    h3_f = PARAMETERS["harmonic3_flux_weight"]
    h2_m = PARAMETERS["harmonic2_dmag_weight"]
    gate_floor = PARAMETERS["sustain_gate_floor"]
    gate_scale = PARAMETERS["sustain_gate_scale"]
    max_cands = PARAMETERS["max_candidates_per_onset"]
    dtw_weight = PARAMETERS["primary_dtw_distance_weight"]

    local_support, selected_support, selected_dmag = [], [], []
    candidates, parents = [], []
    prev_pitches = None
    for i, (_, pitches) in enumerate(score["notes"].groupby("start", sort=True)["pitch"]):
        pitch_vals = np.unique(pitches.to_numpy()).astype(int)
        keys = pitch_vals - 21
        keys = keys[(keys >= 0) & (keys < 88)]
        if not len(keys):
            keys = np.array([0])
        p_flux = np.zeros(n_frames)
        p_dmag = np.zeros(n_frames)
        for k in keys:
            cf = dC_norm[k].copy()
            cm = dMag_norm[k].copy()
            # Require expected fundamental support before harmonics can reinforce a frame.
            f_gate = np.clip(cf / PARAMETERS["pitch_support_threshold"], 0.0, 1.0)
            m_gate = np.clip(cm / PARAMETERS["pitch_support_threshold"], 0.0, 1.0)
            wf, wm = 1.0, 1.0
            if k + 12 < 88:
                cf += h2_f * f_gate * dC_norm[k + 12]
                cm += h2_m * m_gate * dMag_norm[k + 12]
                wf += h2_f
                wm += h2_m
            if k + 19 < 88:
                cf += h3_f * f_gate * dC_norm[k + 19]
                wf += h3_f
            p_flux += cf / wf
            p_dmag += cm / wm
        p_flux /= len(keys)
        p_dmag /= len(keys)

        repeated = (
            prev_pitches is not None
            and set(pitch_vals).issubset(prev_pitches)
            and (score_onsets[i] - score_onsets[i - 1]) < PARAMETERS["repeated_pitch_window_s"]
        )
        prev_pitches = set(pitch_vals)
        spec = p_flux / (0.35 + bg_flux)
        if repeated:
            evidence = (0.60 * p_flux + 0.25 * spec + 0.15 * p_dmag) * b_curve
        else:
            sustain_gate = np.clip(p_dmag / gate_scale, gate_floor, 1.0)
            evidence = (0.40 * p_flux + 0.40 * p_dmag + 0.20 * spec) * sustain_gate * b_curve

        local = abs(frame_times - dtw[i]) <= micro
        local_support.append(float(np.max(p_flux[local], initial=0.0)))

        win_lo = min(dtw[i], alternate[i]) - search_s
        win_hi = max(dtw[i], alternate[i]) + search_s
        win_idx = np.flatnonzero((frame_times >= win_lo) & (frame_times <= win_hi))
        peaks = win_idx[find_peaks(evidence[win_idx], distance=3)[0]] if len(win_idx) >= 3 else np.array([], dtype=int)
        if len(peaks) > max_cands:
            top = np.argpartition(-evidence[peaks], max_cands)[:max_cands]
            peaks = np.sort(peaks[top])

        f_dtw = int(np.clip(round(dtw[i] / frame_s), 0, n_frames - 1))
        dtw_prior = 0.55 if repeated else 0.35
        points = {float(dtw[i]): (dtw_prior * float(evidence[f_dtw]) + (0.20 if repeated else 0.0),
                                  float(p_flux[f_dtw]), float(p_dmag[f_dtw]))}
        for peak in peaks:
            foot = int(peak)
            cutoff = PARAMETERS["attack_foot_fraction"] * p_flux[peak]
            for _ in range(PARAMETERS["attack_foot_frames"]):
                if foot == 0 or p_flux[foot] <= cutoff or p_flux[foot - 1] > p_flux[foot]:
                    break
                foot -= 1
            t = float(frame_times[foot])
            val = float(evidence[peak])
            if t not in points or val > points[t][0]:
                points[t] = (val, float(p_flux[peak]), float(p_dmag[peak]))

        times = np.array(sorted(points))
        vals = np.array([points[t] for t in times])
        strength, pitch_support, mag_rise = vals[:, 0], vals[:, 1], vals[:, 2]
        selected_support.append(pitch_support)
        selected_dmag.append(mag_rise)
        candidates.append(times)

        departure = abs(times - dtw[i])
        blend = dtw_weight * departure + (1 - dtw_weight) * abs(times - alternate[i])
        departure = np.minimum(departure, blend)
        dep_cost = PARAMETERS["repeated_departure_cost_per_s"] if repeated else PARAMETERS["departure_cost_per_s"]
        reward = np.log1p(4.0 * strength) - dep_cost * departure
        if i == 0:
            best = reward
            continue

        dt_score = score_onsets[i] - score_onsets[i - 1]
        dt_expected = dt_score * med_rate
        dt_dtw = max(dtw[i] - dtw[i - 1], frame_s)
        dt_ref = 0.5 * dt_expected + 0.5 * dt_dtw
        interval = times[:, None] - candidates[i - 1][None, :]
        min_gap = frame_s if dt_score < 0.05 else min(0.030, 0.35 * dt_expected)
        reachable = np.isfinite(best)[None, :]
        valid = (interval >= min_gap) & reachable
        # Relax min_gap per candidate if strict gap would make a state unreachable.
        missing_row = ~np.any(valid, axis=1)
        if np.any(missing_row):
            valid[missing_row] = (interval[missing_row] > 0) & reachable
        if not np.any(valid):
            valid = np.broadcast_to(reachable, interval.shape).copy()
        ratio = np.maximum(interval, frame_s) / max(dt_ref, frame_s)
        log_r = np.log(ratio)
        tempo_cost = (PARAMETERS["tempo_jump_cost"] * abs(log_r)
                      + PARAMETERS["compression_penalty"]
                      * np.maximum(0.0, -log_r - PARAMETERS["compression_slack"]) ** 2)
        transitions = np.where(valid, best[None, :] - tempo_cost, -np.inf)
        parent = np.argmax(transitions, axis=1)
        parents.append(parent)
        best = reward + transitions[np.arange(len(times)), parent]

    choice = int(np.argmax(best))
    mapped = np.empty_like(dtw)
    support = np.empty_like(dtw)
    dmag = np.empty_like(dtw)
    for i in range(len(dtw) - 1, -1, -1):
        mapped[i] = candidates[i][choice]
        support[i] = selected_support[i][choice]
        dmag[i] = selected_dmag[i][choice]
        if i:
            choice = parents[i - 1][choice]
    mapped = monotone(mapped)
    wide_search = [bool(abs(m - d) > micro) for m, d in zip(mapped, dtw)]
    return {**interpolate_bars(score, mapped), "note_times": mapped, "pitch_support": support,
            "magnitude_rise": dmag, "local_pitch_support": local_support, "wide_search": wide_search}


def onset_proxy(score: dict, alignment: dict, detected: np.ndarray) -> dict:
    # Count every MIDI note, so chords retain the specified note-on weighting.
    note_times = np.interp(score["notes"].start.to_numpy(), score["onsets"], alignment["note_times"])
    distances = nearest_distance(note_times, detected)
    attacks = np.array([bar["downbeat_attack"] for bar in score["bars"]])
    downbeats = nearest_distance(alignment["bars"][attacks], detected)
    return {"notes": len(distances),
            "note_within_50ms": float(np.mean(distances <= PARAMETERS["proxy_radius_s"])),
            "note_median_ms": float(np.median(distances) * 1000),
            "attack_bars": int(sum(attacks)),
            "downbeat_within_100ms": float(np.mean(downbeats <= 0.1)),
            "downbeat_median_ms": float(np.median(downbeats) * 1000)}


def compare_variants(score: dict, source: dict, target: dict) -> tuple[dict, dict, str]:
    variants = {v: align(score, source[v], target) for v in ("A", "B")}
    proxies = {v: onset_proxy(score, a, target["detected_onsets"]) for v, a in variants.items()}
    chosen = max(variants, key=lambda v: proxies[v]["note_within_50ms"])
    return variants, proxies, chosen


def fingerprint(scores: dict, samples_path: Path, tools: dict) -> str:
    value = {"script": sha256(Path(__file__)), "scores": {m: s["sha256"] for m, s in scores.items()},
             "samples": sha256(samples_path), "tools": tools, "parameters": PARAMETERS}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def self_test(scores: dict, samples: dict, source_features: dict, key: str) -> dict:
    started = time.perf_counter()
    results = {}
    for movement, score in scores.items():
        # Choose the sounding bar nearest the middle, so the pause has an
        # observable end. There is no test-truth input to the aligner.
        pause_bar = min((b for b in score["bars"] if b["downbeat_attack"]),
                        key=lambda b: abs(b["score_t"] - score["end"] / 2))
        pause_at = pause_bar["score_t"]
        length = score["end"]

        def warp(t):
            t = np.asarray(t)
            # Integrate dt_performed/dt_score = 1.025 + .225 sin(2 pi t/L).
            smooth = 1.025 * t + 0.225 * length / (2 * np.pi) * (1 - np.cos(2 * np.pi * t / length))
            return 1 + smooth + 1.5 * (t >= pause_at - 0.001)

        phase = time.perf_counter()
        audio = render(score, samples, warp)
        target = make_features(audio=audio)
        truth = warp(np.array([b["score_t"] for b in score["bars"]]))
        alignments, _, chosen = compare_variants(score, source_features[movement], target)
        refined = refine_onsets(score, audio, alignments[chosen],
                                alignments["B" if chosen == "A" else "A"], target["tuning_cents"])
        metrics = {}
        for variant, aligned in {**alignments, "refined": refined}.items():
            errors = abs(aligned["bars"] - truth) * 1000
            metrics[variant] = {"median_ms": float(np.median(errors)),
                                "p95_ms": float(np.percentile(errors, 95)),
                                "max_ms": float(np.max(errors)),
                                "bar_errors_ms": errors.tolist()}
            log(f"Self-test {movement} {variant}: median {np.median(errors):.1f}, "
                f"p95 {np.percentile(errors, 95):.1f}, max {max(errors):.1f} ms")
        results[movement] = {"refined": metrics.pop("refined"), "variants": metrics,
                             "chosen_variant": chosen, "pause_bar": pause_bar["label"],
                             "pause_score_t": pause_at, "seconds": time.perf_counter() - phase}
    passed = all(r["variants"]["A"]["p95_ms"] <= 100 and r["refined"]["p95_ms"] <= 40
                 and r["refined"]["max_ms"] <= 60 for r in results.values())
    result = {"fingerprint": key, "passed": passed, "movements": results,
              "seconds": time.perf_counter() - started,
              "optimistic": "Same piano samples on both sides; this is not real-recording accuracy."}
    write_json(RUNS / ".align-self-test.json", result)
    return result


def decode_reference(path: Path) -> tuple[np.ndarray, list, list]:
    if sha256(path) != REFERENCE_SHA256:
        raise ValueError("Reference SHA-256 mismatch")
    process = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", str(path),
                              "-af", "silencedetect=noise=-30dB:d=1.5", "-ac", "1",
                              "-ar", str(WAV_SR), "-f", "f32le", "pipe:1"],
                             capture_output=True, check=True)
    audio = np.frombuffer(process.stdout, dtype="<f4").copy()
    stderr = process.stderr.decode(errors="replace")
    events = re.findall(r"silence_(start|end): ([0-9.]+)", stderr)
    gaps, start = [], None
    for kind, value in events:
        if kind == "start":
            start = float(value)
        elif start is not None:
            gaps.append([start, float(value)])
            start = None
    duration = len(audio) / WAV_SR
    interior = [gap for gap in gaps if gap[0] > 1 and gap[1] < duration - 0.1]
    longest = sorted(interior, key=lambda gap: gap[1] - gap[0], reverse=True)[:2]
    if len(longest) != 2:
        raise ValueError("Cannot identify two inter-movement silence gaps")
    selected = sorted(longest)
    bounds = [0.0] + [round(sum(gap) / 2, 2) for gap in selected] + [duration]
    log(f"Decode: {duration:.6f} s; gaps {selected}; cuts {bounds[1:3]}")
    return audio, bounds, gaps


def sensitive_onsets(audio: np.ndarray) -> np.ndarray:
    hop = PARAMETERS["sensitive_onset_hop"]
    envelope = librosa.onset.onset_strength(y=audio, sr=SR, hop_length=hop)
    return librosa.onset.onset_detect(onset_envelope=envelope, sr=SR, hop_length=hop, units="time",
                                      delta=PARAMETERS["sensitive_onset_delta"],
                                      wait=PARAMETERS["sensitive_onset_wait"], backtrack=True)


def proxy_summary(distances: np.ndarray) -> dict:
    return {"count": len(distances), "within_50ms": int(sum(distances <= 0.05)),
            "within_100ms": int(sum(distances <= 0.1)),
            "median_ms": float(np.median(distances) * 1000),
            "p95_ms": float(np.percentile(distances, 95) * 1000),
            "max_ms": float(np.max(distances) * 1000)}


def diagnostics(score: dict, variants: dict, proxies: dict, chosen: str, refined: dict,
                detectors: dict, segment_duration: float) -> dict:
    alignments = {**variants, "refined": refined}
    score_times = np.array([b["score_t"] for b in score["bars"]] + [score["end"]])
    ratios = {v: np.diff(np.r_[a["bars"], a["end"]]) / np.diff(score_times) for v, a in alignments.items()}
    medians = {v: float(np.median(r)) for v, r in ratios.items()}
    attacks = np.array([b["downbeat_attack"] for b in score["bars"]])
    distances, onset_proxies = {}, {}
    for detector, detected in detectors.items():
        distances[detector], onset_proxies[detector] = {}, {}
        for variant, alignment in alignments.items():
            downbeats = np.full(len(attacks), np.nan)
            downbeats[attacks] = nearest_distance(alignment["bars"][attacks].round(3), detected)
            distances[detector][variant] = downbeats
            onset_proxies[detector][variant] = {
                "unique_onsets": proxy_summary(nearest_distance(alignment["note_times"], detected)),
                "attack_downbeats": proxy_summary(downbeats[attacks]),
            }
    default = distances["default512"]
    rows = []
    for i, bar in enumerate(score["bars"]):
        flags = []
        for variant in ("A", "B"):
            ratio = ratios[variant][i]
            if not 0.5 * medians[variant] <= ratio <= 2 * medians[variant]:
                flags.append(f"duration_ratio_{variant}")
            if variants[variant]["bar_repairs"][i]:
                flags.append(f"monotonicity_repair_{variant}")
            inside = (score["onsets"] >= score_times[i] - 0.001) & (score["onsets"] < score_times[i + 1] - 0.001)
            if np.any(variants[variant]["note_repairs"][inside]):
                flags.append(f"note_mapping_monotonicity_repair_{variant}")
        if abs(variants["A"]["bars"][i] - variants["B"]["bars"][i]) > 0.1:
            flags.append("AB_disagreement_over_100ms")
        if bar["downbeat_attack"] and default[chosen][i] > 0.1:
            flags.append("chosen_dtw_attack_far_from_onset")
        if bar["downbeat_attack"] and distances["sensitive256_backtracked"]["refined"][i] > 0.1:
            flags.append("attack_downbeat_far_from_onset")
        if bar["downbeat_sounds"] and not bar["downbeat_attack"]:
            flags.append("tied_continuation_without_midi_attack")
        t = float(refined["bars"][i])
        if i == 0 and t < 0:
            flags.append("opening_downbeat_precedes_reference")
        elif not 0 <= round(t, 3) < segment_duration:
            raise ValueError(f"Bar {bar['measure']} pass {bar['pass']} is outside segment")
        movement_ms = (t - variants[chosen]["bars"][i]) * 1000
        if abs(movement_ms) > 50 + 1e-9:
            flags.append("onset_refinement_over_50ms")
        if refined["bar_repairs"][i]:
            flags.append("monotonicity_repair_refined")
        onsets = score["onsets"]
        pitch_support, rest_span = None, None
        if bar["downbeat_attack"]:
            onset = int(np.argmin(abs(onsets - bar["score_t"])))
            pitch_support = float(refined["pitch_support"][onset])
            if pitch_support < PARAMETERS["pitch_support_threshold"]:
                flags.append("low_attack_support")
        else:
            next_onset = np.searchsorted(onsets, bar["score_t"])
            if 0 < next_onset < len(onsets):
                rest_span = float(refined["note_times"][next_onset] - refined["note_times"][next_onset - 1])
                if rest_span > 2:
                    flags.append("long_rest_interpolation_over_2s")
        rows.append({**bar, "t": round(t, 3), "chosen_variant": chosen,
                     "variants": {v: {"t": round(float(variants[v]["bars"][i]), 3),
                                        "nearest_onset_distance_s": round(float(default[v][i]), 4) if attacks[i] else None,
                                        "duration_ratio": round(float(ratios[v][i]), 4)} for v in ("A", "B")},
                     "nearest_onset_distance_s": round(float(default["refined"][i]), 4) if attacks[i] else None,
                     "sensitive_onset_distance_s": round(float(distances["sensitive256_backtracked"]["refined"][i]), 4) if attacks[i] else None,
                     "refinement_delta_ms": round(float(movement_ms), 1),
                     "pitch_flux_support": pitch_support, "rest_interpolation_span_s": rest_span,
                     "duration_ratio": round(float(ratios["refined"][i]), 4), "flags": flags})
    return {"chosen_variant": chosen, "proxies": proxies, "onset_proxies": onset_proxies,
            "unchecked_rest_or_tied_bars": int(sum(~attacks)), "median_duration_ratio": medians,
            "opening_rate": {v: a["opening_rate"] for v, a in alignments.items()},
            "unclipped_opening_t": {v: a["unclipped_opening_t"] for v, a in alignments.items()},
            "onset_correspondences": [{"score_t": float(t),
                                        "notes": int(sum(abs(score["notes"].start - t) < 0.00001)),
                                        "A": float(variants["A"]["note_times"][i]),
                                        "B": float(variants["B"]["note_times"][i]),
                                        "refined": float(refined["note_times"][i]),
                                        "pitch_flux_support": float(refined["pitch_support"][i]),
                                        "pitch_magnitude_rise": float(refined["magnitude_rise"][i]),
                                        "dtw_local_pitch_flux_support": refined["local_pitch_support"][i],
                                        "wide_search": refined["wide_search"][i],
                                        "monotonicity_repair_A": bool(variants["A"]["note_repairs"][i]),
                                        "monotonicity_repair_B": bool(variants["B"]["note_repairs"][i])}
                                       for i, t in enumerate(score["onsets"])],
            "detected_onsets": detectors["default512"].tolist(),
            "sensitive_backtracked_onsets": detectors["sensitive256_backtracked"].tolist(), "bars": rows}


def write_listening_files(out: Path, movement: str, segment: np.ndarray, rows: list) -> dict:
    right = np.zeros(len(segment))
    expected = np.array([max(0, round(row["t"] * WAV_SR)) for row in rows])
    labels = []
    for row, first in zip(rows, expected):
        if first >= len(right):
            raise ValueError(f"{movement} bar {row['label']} is outside segment")
        count = min(round(0.008 * WAV_SR), len(right) - first)
        frequency = 1800 if row["pass"] > 1 else 1200
        # Cosine begins at +1 on the exact anchor sample, followed by decay.
        click = np.cos(2 * np.pi * frequency * np.arange(count) / WAV_SR)
        click *= np.linspace(1, 0, count)
        right[first:first + count] += click
        label_t = max(0.0, row["t"])
        label = row["label"]
        if row["t"] < 0:
            label += f" [clipped from {row['t']:.3f} s]"
        labels.append(f"{label_t:.3f}\t{label_t:.3f}\t{label}\n")
    target = out / f"click-{movement}.wav"
    sf.write(target, np.column_stack([segment, right]), WAV_SR, subtype="PCM_16")
    (out / f"labels-{movement}.txt").write_text("".join(labels))
    # Read the actual PCM back; quiet samples inside a click are not new clicks.
    wav, sr = sf.read(target, dtype="int16", always_2d=True)
    active = np.flatnonzero(wav[:, 1])
    starts = active[np.r_[True, np.diff(active) > round(0.01 * sr)]]
    if len(starts) != len(rows) or np.max(abs(starts - expected)) > 1:
        raise ValueError(f"Click read-back failed in {movement}")
    if sr != WAV_SR or wav.shape != (len(segment), 2):
        raise ValueError(f"WAV format or duration mismatch in {movement}")
    return {"anchors": len(rows), "wav_frames": len(wav), "wav_duration_s": len(wav) / sr,
            "clipped_clicks": sum(row["t"] < 0 for row in rows),
            "clicks_read_back": len(starts), "maximum_click_error_samples": int(max(abs(starts - expected)))}


def report(out: Path, tools: dict, scores: dict, sample_path: Path, bounds: list,
           gaps: list, test: dict, details: dict, phases: dict, sanity: dict) -> None:
    lines = ["# Offline alignment probe — Loriod 1961", "",
             "The real-data numbers measure coincidence with detected onsets. "
             "Bar accuracy still needs a listening pass.", "",
             "## Inputs and tools", "", f"- Reference SHA-256: `{REFERENCE_SHA256}` (verified).",
             f"- Piano samples SHA-256: `{sha256(sample_path)}`; viewer SHA-384 SRI verified."]
    lines += [f"- MEI {m} SHA-256: `{s['sha256']}`." for m, s in scores.items()]
    lines += [f"- Script SHA-256: `{sha256(Path(__file__))}`.",
              "- Tools: " + "; ".join(f"{k} {v}" for k, v in tools.items()) + ".", "",
              "## Segments", "", "Reference clock is the ffmpeg decode, never MP3 header duration. "
              "The two longest interior −30 dB silence gaps (minimum 1.5 s) are split at their midpoints; "
              "cuts are rounded to 0.01 s before segment extraction.", ""]
    lines += [f"- {m}: {bounds[i]:.2f}–{bounds[i + 1]:.2f} file seconds."
              for i, m in enumerate(MOVEMENTS)]
    lines += [f"- All detected silence gaps: {json.dumps(gaps)}.", "",
              "## Method and selection rule", "",
              "A: Verovio MIDI note list → synctoolbox csv_tools pitch/onset features. "
              "B: the same note list rendered with the viewer's piano samples, velocity scaling and 10 ms release "
              "→ audio pitch/onset features. Recording features use the same audio route. "
              "Both use log-compressed pitch chroma and DLNCO with sync_via_mrmsdtw. "
              "Audio filterbanks use an automatically estimated tuning offset. One parameter set applies everywhere.",
              "", f"Parameters: `{json.dumps(PARAMETERS, sort_keys=True)}`.", "",
              "Choose the variant with the larger share of all MIDI note-ons within 50 ms of a detected "
              "recording onset (librosa onset_detect, 22050 Hz, hop 512, defaults otherwise); ties choose A. "
              "Chords count once per note. The default detector also defines padded active spans for DTW. "
              "Matching DLNCO peaks select note correspondences within the path, with an exact-pitch "
              "filterbank check for attacks next to long pauses.", "",
              "After selection, tuning-compensated 88-key CQT flux (fundamental plus 2nd and 3rd "
              "harmonics), sustained post-attack magnitude rise, spectral specificity, and broadband "
              "onset strength score attack feet at hop 128 across a ±1.5 s window around DTW. "
              "Non-repeated pitches are gated by sustained magnitude rise so transient hammer bleed "
              "from other keys cannot hijack an onset; repeated pitches use flux and a tighter DTW "
              "tether. A monotone Viterbi path balances exact-pitch evidence with DTW proximity "
              "and asymmetric inter-onset compression penalties.", "",
              "Bar starts are interpolated between note onsets. The opening rest is extrapolated "
              "using the median of the first six local onset-interval ratios. Movement I's opening "
              "downbeat precedes the reference copy. The JSON retains that negative estimate. "
              "The listening WAV click and Audacity label are clamped to 0 s.", "",
              "## Known-truth self-test", "", test["optimistic"], "",
              "Performed/score rate is 1.025 + 0.225 sin(2πt/L), spanning 0.8–1.25, with 1 s "
              "leading silence and a 1.5 s pause near the middle. Errors include every played bar.", "",
              "| Movement | Alignment | Median ms | p95 ms | Max ms |", "|---|---|---:|---:|---:|"]
    for m, result in test["movements"].items():
        for v, row in {**result["variants"], "refined": result["refined"]}.items():
            lines.append(f"| {m} | {v} | {row['median_ms']:.1f} | {row['p95_ms']:.1f} | {row['max_ms']:.1f} |")
    lines += ["", "Required in every movement: A p95 ≤100 ms, refined p95 ≤40 ms and max ≤60 ms. "
              f"**{'PASS' if test['passed'] else 'FAIL'}**.", "",
              "## Real-data onset proxies", "",
              "The default hop-512 detector contributes to DTW and variant selection. The sensitive "
              "hop-256 detector (delta 0.02, wait 4, backtrack on) is not used by DTW or variant "
              "selection, but it shares librosa's spectral-flux onset-strength family with the refiner's "
              "broadband term, so post-refinement onset coincidence is partly circular. Nearest-onset "
              "distances can also count a nearby wrong note as a match. "
              "The 68 rest/tied downbeats (57 rests, 11 tied continuations) are unchecked by either proxy.", ""]
    for m, detail in details.items():
        a, b = (detail["proxies"][v]["note_within_50ms"] for v in ("A", "B"))
        lines.append(f"- {m}: chose {detail['chosen_variant']} (weighted note-ons within 50 ms, "
                     f"A {a:.1%}, B {b:.1%}). Unchecked downbeats: {detail['unchecked_rest_or_tied_bars']}.")
    for detector in ("default512", "sensitive256_backtracked"):
        lines += ["", f"### {detector}", "",
                  "| Movement | Alignment | Unique onsets ≤50 ms / ≤100 ms | Median / p95 ms | "
                  "Attack downbeats ≤50 ms / ≤100 ms | Median / p95 ms |",
                  "|---|---|---:|---:|---:|---:|"]
        for m, detail in details.items():
            for v, summary in detail["onset_proxies"][detector].items():
                cells = [f"| {m} | {v}"]
                for p in (summary["unique_onsets"], summary["attack_downbeats"]):
                    cells.append(f"{p['within_50ms']}/{p['count']} / {p['within_100ms']}/{p['count']} "
                                 f"| {p['median_ms']:.1f} / {p['p95_ms']:.1f}")
                lines.append(" | ".join(cells) + " |")
    priority_flags = {"onset_refinement_over_50ms", "low_attack_support",
                      "long_rest_interpolation_over_2s", "attack_downbeat_far_from_onset",
                      "opening_downbeat_precedes_reference"}
    lines += ["", "## Spot-check first", "",
              "Priority bars for listening checks: moved >50 ms (`onset_refinement_over_50ms`), "
              "weak attack support (`low_attack_support`), far from sensitive onset "
              "(`attack_downbeat_far_from_onset`), long rest interpolation (`long_rest_interpolation_over_2s`), "
              "or negative opening anchor (`opening_downbeat_precedes_reference`). "
              "Additional diagnostic-only flags (tied continuations, A/B-only duration/repair notes) "
              "remain in `diagnostics.json`.", ""]
    other_only = 0
    for m, detail in details.items():
        flagged = [row for row in detail["bars"] if priority_flags.intersection(row["flags"])]
        other_only += sum(bool(row["flags"]) and not priority_flags.intersection(row["flags"])
                          for row in detail["bars"])
        for row in flagged:
            shown = [f for f in row["flags"] if f in priority_flags]
            lines.append(f"- {m} bar {row['label']} at {row['t']:.3f} s "
                         f"({row['refinement_delta_ms']:+.1f} ms from chosen DTW) — {', '.join(shown)}.")
    lines.append(f"\n({other_only} additional bars carry diagnostic-only flags in `diagnostics.json`.)")
    lines.append("")
    lines += ["## Output read-back sanity", ""]
    for m, row in sanity.items():
        lines.append(f"- {m}: {row['anchors']} anchors, WAV {row['wav_duration_s']:.6f} s "
                     f"({row['wav_frames']} frames), {row['clicks_read_back']} clicks read back; "
                     f"{row['clipped_clicks']} clipped, max click offset {row['maximum_click_error_samples']} samples. "
                     f"Expected anchors/clicks: {COUNTS[m]}.")
    lines += ["", "Click WAVs are 44.1 kHz, PCM 16-bit stereo: reference mono downmix on the left, "
              "clicks alone on the right. Each click starts at full amplitude at its clamped anchor sample, "
              "lasts 8 ms, and is 1200 Hz on pass 1 or 1800 Hz on later passes.", "",
              "In Audacity, open click-I.wav (then II and III), and use File → Import → Labels to load "
              "the matching labels-I.txt. Labels are segment-relative bar numbers; ‘(2)’ means pass 2. "
              "Use headphones or split the stereo track to control the reference and click levels separately. "
              "Start with flagged bars, bar 1, both repeat transitions in II, and the long rests in III.", "",
              "## Run times", ""]
    lines += [f"- {phase}: {seconds:.3f} s." for phase, seconds in phases.items()]
    lines += [f"- Self-test computation (including when reused from cache): {test['seconds']:.3f} s."]
    if "invocation_seconds" in test:
        lines += [f"- Separate self-test verification invocation: {test['invocation_seconds']:.3f} s.",
                  f"- Combined verification invocations: "
                  f"{test['invocation_seconds'] + phases['total this invocation']:.3f} s."]
    lines.append("")
    (out / "report.md").write_text("\n".join(lines))


def main(argv=None) -> int:
    started = STARTED
    load_started = time.perf_counter()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--reference", type=Path, help="local MP3 with the verified reference hash")
    parser.add_argument("--samples", type=Path, default=RUNS / "audio-sync-ref" / "acoustic_grand_piano-mp3.js")
    parser.add_argument("--out", type=Path, default=RUNS / "audio-sync-2026-11-15")
    parser.add_argument("--sources-from", type=Path, help="copy movement sources from this recording JSON")
    parser.add_argument("--draft-out", type=Path, help="combined recording JSON (default: OUT/SOURCES_FROM basename)")
    parser.add_argument("--allow-overwrite-anchors", action="store_true",
                        help="allow --sources-from when the source JSON has non-dtw anchors or matches output path")
    parser.add_argument("--self-test", action="store_true", help="known-truth synthetic test; no reference needed")
    args = parser.parse_args(argv)
    if not args.self_test and args.reference is None:
        parser.error("--reference is required unless --self-test is used")
    if not args.self_test and not args.out.resolve().is_relative_to(RUNS.resolve()):
        parser.error("--out must be inside validation/runs/")
    if args.draft_out and not args.sources_from:
        parser.error("--draft-out requires --sources-from")
    if args.self_test and args.sources_from:
        parser.error("--sources-from requires a reference run")
    sources, draft_path = {}, None
    if args.sources_from:
        draft_path = args.draft_out or args.out / args.sources_from.name
        if not draft_path.resolve().is_relative_to(RUNS.resolve()):
            parser.error("--draft-out must be inside validation/runs/")
        reserved = {"anchors.json", "diagnostics.json", "report.md"} | {
            name for m in MOVEMENTS for name in (f"click-{m}.wav", f"labels-{m}.txt")}
        reserved_paths = {(args.out / name).resolve() for name in reserved}
        if draft_path.resolve() in reserved_paths:
            parser.error("--draft-out would overwrite another alignment output")
        if args.sources_from.resolve() in reserved_paths:
            parser.error("--sources-from would be overwritten by alignment outputs; pass a distinct --out")
        if not args.allow_overwrite_anchors and draft_path.resolve() == args.sources_from.resolve():
            parser.error("refusing to overwrite --sources-from in place; pass a distinct --draft-out or --allow-overwrite-anchors")
        existing = json.loads(args.sources_from.read_text())
        non_dtw = 0
        for m in MOVEMENTS:
            mvt_obj = existing.get("movements", {}).get(m, {})
            entries = mvt_obj.get("sources")
            if not isinstance(entries, list):
                parser.error(f"--sources-from has no sources list for movement {m}")
            non_dtw += sum(a.get("how") not in (None, "dtw") for a in mvt_obj.get("anchors", []))
            sources[m] = entries
        if non_dtw and not args.allow_overwrite_anchors:
            parser.error(f"--sources-from contains {non_dtw} non-dtw (corrected/tapped) anchors; "
                         "pass --allow-overwrite-anchors to discard them")
    tools = versions()
    phases = {"imports": load_started - started}
    scores = load_scores()
    samples = load_samples(args.samples)
    phases["load scores and decode piano samples"] = time.perf_counter() - load_started
    phase = time.perf_counter()
    source_features = {}
    for m, score in scores.items():
        log(f"Score features {m}: MIDI and rendered samples")
        source_features[m] = {"A": make_features(score=score),
                              "B": make_features(audio=render(score, samples))}
    phases["score features, both variants"] = time.perf_counter() - phase
    key = fingerprint(scores, args.samples, tools)
    cache = RUNS / ".align-self-test.json"
    test = json.loads(cache.read_text()) if cache.exists() else None
    phase = time.perf_counter()
    if args.self_test or not test or test.get("fingerprint") != key:
        test = self_test(scores, samples, source_features, key)
    else:
        log("Reusing fingerprint-matched self-test")
    phases["self-test this invocation"] = time.perf_counter() - phase
    if args.self_test:
        test["invocation_seconds"] = time.perf_counter() - started
        write_json(cache, test)
        log(f"Self-test {'PASS' if test['passed'] else 'FAIL'}; total {time.perf_counter() - started:.2f} s")
        return 0 if test["passed"] else 1
    args.out.mkdir(parents=True, exist_ok=True)
    phase = time.perf_counter()
    audio, bounds, gaps = decode_reference(args.reference)
    phases["reference hash, ffmpeg decode and segmentation"] = time.perf_counter() - phase
    anchors, details, sanity = {}, {}, {}
    for i, m in enumerate(MOVEMENTS):
        score = scores[m]
        first, last = round(bounds[i] * WAV_SR), round(bounds[i + 1] * WAV_SR)
        segment = audio[first:last]
        phase = time.perf_counter()
        mono = librosa.resample(segment, orig_sr=WAV_SR, target_sr=SR)
        target = make_features(audio=mono)
        detected = target["detected_onsets"]
        phases[f"{m} recording features and onset detector"] = time.perf_counter() - phase
        phase = time.perf_counter()
        variants, proxies, chosen = compare_variants(score, source_features[m], target)
        phases[f"{m} DTW A and B"] = time.perf_counter() - phase
        for v in variants:
            log(f"Real {m} {v}: note-ons ≤50ms {proxies[v]['note_within_50ms']:.1%}; "
                f"attack downbeats ≤100ms {proxies[v]['downbeat_within_100ms']:.1%}")
        phase = time.perf_counter()
        refined = refine_onsets(score, mono, variants[chosen], variants["B" if chosen == "A" else "A"],
                                target["tuning_cents"])
        detectors = {"default512": detected, "sensitive256_backtracked": sensitive_onsets(mono)}
        details[m] = diagnostics(score, variants, proxies, chosen, refined, detectors, len(segment) / WAV_SR)
        phases[f"{m} onset refinement and diagnostics"] = time.perf_counter() - phase
        p = details[m]["onset_proxies"]["sensitive256_backtracked"]["refined"]["attack_downbeats"]
        log(f"Real {m} refined: sensitive attack downbeats ≤100ms {p['within_100ms']}/{p['count']}")
        details[m]["recording_tuning_cents"] = target["tuning_cents"]
        rows = details[m]["bars"]
        times = np.array([row["t"] for row in rows])
        if not np.all(np.diff(times) > 0):
            raise ValueError(f"Rounded anchors are not strictly increasing in {m}")
        if m != "I" and times[0] < 0:
            raise ValueError(f"{m}: opening anchor is outside the segment")
        anchors[m] = {"anchors": [{"measure": row["measure"], "pass": row["pass"],
                                   "t": row["t"], "how": "dtw"} for row in rows]}
        phase = time.perf_counter()
        sanity[m] = write_listening_files(args.out, m, segment, rows)
        phases[f"{m} listening outputs and PCM read-back"] = time.perf_counter() - phase
        log(f"{m}: choose {chosen}, {sum(bool(r['flags']) for r in rows)} flagged bars; {sanity[m]}")
    result = {"recording": {"performer": "Yvonne Loriod", "year": 1961, "label": "Véga C 30 A 309"},
              "reference": {"note": "local reference copy; see docs/audio-sync-plan.md",
                            "sha256": REFERENCE_SHA256, "decoder": tools["ffmpeg"],
                            "movements": {m: [round(bounds[i], 2), round(bounds[i + 1], 2)]
                                          for i, m in enumerate(MOVEMENTS)}}, "movements": anchors}
    write_json(args.out / "anchors.json", result)
    if draft_path:
        draft_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(draft_path, {**result, "movements": {m: {**a, "sources": sources[m]}
                                                      for m, a in anchors.items()}})
    phases["total this invocation"] = time.perf_counter() - started
    write_json(args.out / "diagnostics.json", {"parameters": PARAMETERS, "tools": tools,
               "self_test": test, "phases_seconds": phases, "sanity": sanity, "movements": details})
    report(args.out, tools, scores, args.samples, bounds, gaps, test, details, phases, sanity)
    log(f"Wrote 165 anchors and listening files to {args.out}; total {time.perf_counter() - started:.2f} s")
    return 0 if test["passed"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Alignment failed: {error}") from error
