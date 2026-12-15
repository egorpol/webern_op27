// Standalone fallback. The viewer supplies the sync module's fitter.
function fitAffineSource(pairs) {
  if (!Array.isArray(pairs) || pairs.length < 2) throw new Error('At least two calibration pairs are required.');
  const n = pairs.length;
  let refMean = 0, mediaMean = 0;
  for (const { refTime, mediaTime } of pairs) {
    if (!Number.isFinite(refTime) || !Number.isFinite(mediaTime)) throw new Error('Calibration times must be finite.');
    refMean += refTime / n;
    mediaMean += mediaTime / n;
  }
  let variance = 0, covariance = 0;
  for (const { refTime, mediaTime } of pairs) {
    variance += (refTime - refMean) ** 2;
    covariance += (refTime - refMean) * (mediaTime - mediaMean);
  }
  if (!(variance > 0) || pairs.every(({ refTime }) => refTime === pairs[0].refTime)) {
    throw new Error('Calibration pairs need distinct reference times.');
  }
  const rate = covariance / variance;
  const offset = mediaMean - rate * refMean;
  const residuals = pairs.map(({ refTime, mediaTime }) => mediaTime - (offset + rate * refTime));
  const maxResidual = residuals.reduce((max, r) => Math.max(max, Math.abs(r)), 0);
  const rmsResidual = Math.sqrt(residuals.reduce((sum, r) => sum + r ** 2 / n, 0));
  return { offset, rate, n, maxResidual, rmsResidual, residuals };
}

function referenceLookup(anchors) {
  const byMeasure = new Map();
  for (const { measure, pass, t } of anchors) {
    if (!byMeasure.has(measure)) byMeasure.set(measure, new Map());
    byMeasure.get(measure).set(pass, t);
  }
  return (measure, pass) => {
    const refTime = byMeasure.get(measure)?.get(pass);
    if (!Number.isFinite(refTime)) throw new Error(`No anchor for ${measure}, pass ${pass}.`);
    return refTime;
  };
}

export function computeCalibration(taps, anchors, fitFn = fitAffineSource) {
  const referenceTime = referenceLookup(anchors);
  const pairs = taps.map(({ measure, pass, ytTime }) => {
    const refTime = referenceTime(measure, pass);
    if (!Number.isFinite(ytTime)) throw new Error('Tap times must be finite.');
    return { refTime, mediaTime: ytTime };
  });
  return { ...fitFn(pairs), taps: taps.map(({ measure, pass, ytTime }) => ({ measure, pass, ytTime })) };
}

export function pickLandmarks(anchors) {
  const landmarks = anchors.map(({ measure, pass, t }, index) => ({ index, measure, pass, t }));
  const start = landmarks[0] ?? null;
  if (landmarks.length < 3) return { start, mid: null, end: landmarks[1] ?? null };
  const span = landmarks.at(-1).t - start.t;
  const nearest = (fraction, from, to) => {
    const target = start.t + span * fraction;
    return landmarks.slice(from, to).reduce((best, bar) =>
      Math.abs(bar.t - target) < Math.abs(best.t - target) ? bar : best);
  };
  const mid = nearest(0.5, 1, -1);
  return { start, mid, end: nearest(0.9, mid.index + 1) };
}

export function computeOffsetCheckpoints(checkpoints, anchors, fitFn = fitAffineSource) {
  const referenceTime = referenceLookup(anchors);
  const pairs = checkpoints.map((entry) => {
    const { measure, pass, offset, rate } = entry;
    const refTime = referenceTime(measure, pass);
    const hasSavedMedia = entry.mediaTime !== undefined && entry.mediaTime !== null;
    const mediaTime = hasSavedMedia ? entry.mediaTime : offset + rate * refTime;
    if (![offset, rate, mediaTime].every(Number.isFinite)) {
      throw new Error('Checkpoint offsets, rates and times must be finite.');
    }
    return { refTime, mediaTime };
  });
  if (new Set(pairs.map(({ refTime }) => refTime)).size < 2) {
    throw new Error('Save checkpoints at two distinct reference times to fit offset and rate.');
  }
  return { ...fitFn(pairs), method: 'checkpoints', checkpoints: structuredClone(checkpoints) };
}

export function nudgeAnchor(anchors, index, deltaSeconds, minGap = 0.01) {
  if (!Number.isInteger(index) || !anchors[index] || !Number.isFinite(deltaSeconds) ||
      !Number.isFinite(minGap) || minGap < 0) throw new Error('Invalid bar, nudge, or minimum gap.');
  const anchor = anchors[index];
  const t = Number((anchor.t + deltaSeconds).toFixed(3));
  const gap = Math.min(t - (anchors[index - 1]?.t ?? -Infinity), (anchors[index + 1]?.t ?? Infinity) - t);
  // Decimal boundaries can differ by a few floating-point ulps after subtraction.
  if (!Number.isFinite(t) || gap <= minGap + 1e-12) {
    throw new Error(`Bar time must stay more than ${minGap * 1000} ms from its neighbors.`);
  }
  const edited = anchors.slice();
  edited[index] = { ...anchor, t, how: 'corrected' };
  return edited;
}

export function computeLoopBounds(barRefTime, { offset, rate }, leadIn = 1.5, tail = 2.0, duration = Infinity) {
  if (![barRefTime, offset, rate, leadIn, tail].every(Number.isFinite) || rate <= 0 || leadIn < 0 || tail <= 0) {
    throw new Error('Loop bounds require finite times and positive rate and tail.');
  }
  let start = Math.max(0, offset + rate * (barRefTime - leadIn));
  let end = Math.max(start + 0.5, offset + rate * (barRefTime + tail));
  if (Number.isFinite(duration) && duration > 0) {
    const cap = duration > 0.3 ? duration - 0.15 : duration;
    end = Math.min(end, cap);
    if (start >= end) start = Math.max(0, end - Math.min(0.5, end));
  }
  return { start, end };
}

export function applyCalibrationToRecording(recordingJson, movement, calibration) {
  const copy = structuredClone(recordingJson);
  const source = copy.movements?.[movement]?.sources?.[0];
  if (!source) throw new Error(`Movement ${movement} has no source to calibrate.`);
  const { offset, rate, n, maxResidual, taps, fit } = calibration;
  if (!Number.isFinite(offset) || !Number.isFinite(rate) || rate <= 0) {
    throw new Error('Enter a finite offset and a finite positive rate.');
  }
  const metadata = calibration.method === 'checkpoints'
    ? { method: calibration.method, n, maxResidual, rmsResidual: calibration.rmsResidual,
        residuals: calibration.residuals, checkpoints: calibration.checkpoints }
    : fit !== undefined ? fit : { n, maxResidual, taps };
  Object.assign(source, { offset, rate, fit: structuredClone(metadata) });
  return copy;
}

export function mountCalibration(container, api) {
  const doc = container.ownerDocument;
  const make = (tag, text, parent) => {
    const element = doc.createElement(tag);
    if (text) element.textContent = text;
    parent?.append(element);
    return element;
  };
  const button = (parent, text, action, label) => {
    const element = make('button', text, parent);
    element.type = 'button';
    element.className = 'button';
    if (label) element.setAttribute('aria-label', label);
    element.addEventListener('click', () => run(action));
    return element;
  };
  const controls = (parent) => {
    const group = make('div', '', parent);
    group.className = 'calibration-controls';
    return group;
  };
  const { anchors: original, movement } = api;
  let anchors = original;
  const source = api.getRecording().movements[movement].sources[0];
  let calibration = { offset: source.offset, rate: source.rate, fit: source.fit ?? null };
  let tapFit = null, pendingTap = false, looping = false, lastLoopSeekMs = 0, currentSpeed = 1;
  const taps = structuredClone(source.fit?.taps ?? []);
  const checkpoints = structuredClone(source.fit?.checkpoints ?? []);
  const barLabel = ({ measure, pass }) => `Bar ${api.getMeasureNumber(measure) ?? measure}${pass > 1 ? ` (pass ${pass})` : ''}`;

  const root = make('section', '', container);
  root.dataset.calibrateRoot = '';
  make('h2', 'Recording calibration', root);
  const section = (heading) => {
    const group = make('section', '', root);
    make('h3', heading, group);
    return group;
  };
  const primary = section('Offset & Rate (no tapping)');
  const inputs = controls(primary);
  const numberInput = (name, hook) => {
    const input = make('input', '', make('label', `${name} `, inputs));
    input.type = 'number';
    input.step = 'any';
    input.dataset[hook] = '';
    input.addEventListener('input', () => run(() => manual(offset.valueAsNumber, rate.valueAsNumber, false)));
    return input;
  };
  const offset = numberInput('Offset (s)', 'calOffset');
  const rate = numberInput('Rate', 'calRate');
  const nudges = controls(primary);
  for (const delta of [-1, -0.25, -0.05, -0.01, 0.01, 0.05, 0.25, 1]) {
    const sign = delta < 0 ? '−' : '+';
    const label = Math.abs(delta) === 1 ? `${sign}1 s` : `${sign}${Math.abs(delta) * 1000} ms`;
    button(nudges, label, () => manual(
      Number((calibration.offset + delta).toFixed(9)), calibration.rate)).dataset.offsetDelta = delta;
  }
  button(nudges, 'Align start to 0 s', () => {
    if (anchors[0].t !== 0) manual(Number((-calibration.rate * anchors[0].t).toFixed(9)), calibration.rate);
  });
  button(nudges, 'Reset rate to 1.0', () => manual(calibration.offset, 1));

  const checkpointSection = section('Start / Mid / End Checkpoints');
  const jumps = controls(checkpointSection);
  for (const name of ['Start', 'Mid', 'End']) {
    const jump = () => {
      const landmark = pickLandmarks(anchors)[name.toLowerCase()];
      select.value = landmark.index;
      refreshBar();
      jumpToBar();
    };
    button(jumps, `Jump ${name}`, jump).disabled = !pickLandmarks(anchors)[name.toLowerCase()];
  }
  button(jumps, 'Jump −3 s', () => {
    const time = api.getCurrentMediaTime();
    if (!Number.isFinite(time)) throw new Error('Load the player to seek.');
    api.seekToMediaTime(Math.max(0, time - 3));
  });
  const playbackRow = controls(checkpointSection);
  make('span', 'Speed:', playbackRow);
  const speedButtons = [0.25, 0.5, 1].map((speed) => {
    const btn = button(playbackRow, `${speed}×`, () => {
      if (typeof api.setPlaybackRate !== 'function') throw new Error('Playback speed control is unavailable.');
      api.setPlaybackRate(speed);
      currentSpeed = speed;
      syncSpeedButtons(speed);
      message.textContent = `Playback speed set to ${speed}×.`;
    }, `Set playback speed to ${speed}x`);
    btn.dataset.calSpeed = String(speed);
    btn.setAttribute('aria-pressed', String(speed === 1));
    return [speed, btn];
  });
  const loopButton = button(playbackRow, 'Loop bar (±2 s)', () => {
    if (looping) {
      setLooping(false);
      message.textContent = 'Loop stopped.';
      return;
    }
    const time = api.getCurrentMediaTime();
    if (!Number.isFinite(time)) throw new Error('Load the player to loop.');
    const { start } = computeLoopBounds(selected().t, currentCalibration(), 1.5, 2.0, api.getDuration?.());
    lastLoopSeekMs = Date.now();
    api.seekToMediaTime(start);
    if (api.getPlaybackState?.() === 'ended') api.resumePlayback?.();
    setLooping(true);
    message.textContent = `Looping ${barLabel(selected())} (−1.5 s to +2.0 s).`;
  });
  loopButton.dataset.calLoop = '';
  loopButton.setAttribute('aria-pressed', 'false');
  const checkpointActions = controls(checkpointSection);
  button(checkpointActions, 'Save offset checkpoint', () => {
    const { measure, pass, t } = selected();
    const { offset, rate } = calibration;
    const mediaTime = Number((offset + rate * t).toFixed(6));
    const i = checkpoints.findIndex((entry) => entry.measure === measure && entry.pass === pass);
    checkpoints[i === -1 ? checkpoints.length : i] = { measure, pass, offset, rate, mediaTime };
    pendingTap = false;
    refreshCheckpoints();
    message.textContent = `Checkpoint saved for ${barLabel(selected())}.`;
  });
  const fitButton = button(checkpointActions, 'Fit offset & rate', () => {
    const fit = computeOffsetCheckpoints(checkpoints, anchors, api.fitFn);
    commit(fit, 'Checkpoint fit applied.');
    refreshCheckpoints(fit);
  });
  const checkpointList = make('ol', '', checkpointSection);
  checkpointList.dataset.calCheckpoints = '';
  const report = make('output', '', checkpointSection);
  report.setAttribute('aria-live', 'polite');

  const spot = section('Single-bar spot-nudge');
  const select = make('select', '', make('label', 'Target bar ', spot));
  for (const [i, anchor] of anchors.entries()) make('option', barLabel(anchor), select).value = i;
  select.addEventListener('change', refreshBar);
  const barInfo = make('span', '', spot);
  barInfo.dataset.calBarInfo = '';
  const barActions = controls(spot);
  for (const delta of [-0.05, -0.025, 0.025, 0.05]) {
    const label = `Bar ${delta < 0 ? '−' : '+'}${Math.abs(delta) * 1000} ms`;
    button(barActions, label, () => {
      applyBarEdit(nudgeAnchor(anchors, Number(select.value), delta), 'Bar correction applied.');
    }).dataset.barDelta = delta;
  }
  button(barActions, 'Reset bar', () => {
    const i = Number(select.value);
    const reset = anchors.slice();
    reset[i] = original[i];
    applyBarEdit(reset, 'Bar reset.');
  });
  button(barActions, 'Jump to bar (−1.5 s)', jumpToBar);

  const fallback = section('Apply, Export & Optional Tap Fallback');
  const actions = controls(fallback);
  button(actions, 'Apply live', () => {
    commit(currentCalibration(), 'Calibration applied.');
  });
  button(actions, 'Download JSON', () => {
    const output = applyCalibrationToRecording(api.getRecording(), movement, currentCalibration());
    output.movements[movement].anchors = structuredClone(anchors);
    const url = URL.createObjectURL(new Blob([JSON.stringify(output, null, 2) + '\n'], { type: 'application/json' }));
    const link = make('a');
    link.href = url;
    link.download = api.filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  button(actions, 'Tap bar now', tap);
  const list = make('ul', '', fallback);
  const tapReport = make('p', '', fallback);
  const message = make('p', '', root);
  message.setAttribute('role', 'status');
  const details = make('details', '', root);
  make('summary', 'Clock diagnostics', details);
  const diagnostics = make('pre', '', details);

  function run(action) {
    try { action(); } catch (error) { message.textContent = error.message; }
  }

  function showTransform() {
    offset.value = calibration.offset;
    rate.value = calibration.rate;
  }

  function currentCalibration() {
    if (pendingTap && tapFit) {
      return checkpoints.length ? { ...tapFit, checkpoints: structuredClone(checkpoints) } : tapFit;
    }
    const base = structuredClone(calibration);
    if (base.method === 'checkpoints') {
      const sameCheckpoints = JSON.stringify(base.checkpoints ?? []) === JSON.stringify(checkpoints);
      if (sameCheckpoints && !taps.length) return base;
      const fit = {
        method: sameCheckpoints ? 'checkpoints' : 'manual-nudge',
        ...(sameCheckpoints ? {
          n: base.n, maxResidual: base.maxResidual, rmsResidual: base.rmsResidual, residuals: base.residuals,
        } : {}),
        ...(checkpoints.length ? { checkpoints: structuredClone(checkpoints) } : {}),
        ...(taps.length ? { taps: structuredClone(taps) } : {}),
      };
      return { offset: base.offset, rate: base.rate, fit };
    }
    if (!checkpoints.length && !taps.length) {
      if (base.fit && ('checkpoints' in base.fit || 'taps' in base.fit)) {
        const cleaned = structuredClone(base.fit);
        delete cleaned.checkpoints;
        delete cleaned.taps;
        return { offset: base.offset, rate: base.rate, fit: cleaned };
      }
      return base;
    }
    const fit = { ...(base.fit ?? { method: 'manual-nudge' }) };
    if (checkpoints.length) fit.checkpoints = structuredClone(checkpoints);
    else delete fit.checkpoints;
    if (taps.length) fit.taps = structuredClone(taps);
    else delete fit.taps;
    return { offset: base.offset, rate: base.rate, fit };
  }

  function commit(next, status, updateInputs = true) {
    api.applyCalibration(next);
    calibration = next;
    pendingTap = false;
    if (updateInputs) showTransform();
    message.textContent = status;
  }

  function manual(offset, rate, updateInputs = true) {
    if (!Number.isFinite(offset) || !Number.isFinite(rate) || rate <= 0) {
      throw new Error('Enter a finite offset and a finite positive rate.');
    }
    const fit = {
      method: 'manual-nudge',
      ...(checkpoints.length ? { checkpoints: structuredClone(checkpoints) } : {}),
      ...(taps.length ? { taps: structuredClone(taps) } : {}),
    };
    commit({ offset, rate, fit }, 'Offset and rate applied.', updateInputs);
    refreshCheckpoints();
  }

  function fitText({ offset, rate, n, maxResidual }) {
    const status = maxResidual <= 0.08 ? 'within 80 ms' : 'above 80 ms';
    return `Offset ${offset.toFixed(4)} s · Rate ${rate.toFixed(6)} · n = ${n} · Max residual ${(maxResidual * 1000).toFixed(1)} ms (${status})`;
  }

  function refreshCheckpoints(fit) {
    const count = checkpoints.length;
    fitButton.disabled = count < 2;
    let previewFit = fit;
    if (!previewFit && count >= 2) {
      try { previewFit = computeOffsetCheckpoints(checkpoints, anchors, api.fitFn); } catch { previewFit = null; }
    }
    checkpointList.replaceChildren();
    for (const [i, entry] of checkpoints.entries()) {
      const row = make('li', '', checkpointList);
      const name = barLabel(entry);
      const resMs = previewFit?.residuals?.[i] * 1000;
      const res = Number.isFinite(resMs) ? ` (${resMs < 0 ? '' : '+'}${resMs.toFixed(1)} ms)` : '';
      const media = Number.isFinite(entry.mediaTime) ? ` · media ${entry.mediaTime.toFixed(3)} s` : '';
      make('span', `${name} · offset ${entry.offset.toFixed(3)} s${media}${res}`, row);
      button(row, 'Delete', () => { checkpoints.splice(i, 1); refreshCheckpoints(); }, `Delete checkpoint for ${name}`);
    }
    const fitSummary = fit ? fitText(fit) + ` · RMS ${(fit.rmsResidual * 1000).toFixed(1)} ms`
      : `${count} saved checkpoint${count === 1 ? '' : 's'}`;
    const dof = count === 2 ? ' · 0 DOF. Add a 3rd interior checkpoint to check the fit.'
      : count > 2 ? ` · ${count - 2} DOF` : '';
    report.textContent = fitSummary + dof;
  }

  function selected() {
    return anchors[Number(select.value)];
  }

  function refreshBar() {
    const { t, how } = selected();
    barInfo.textContent = ` ${t.toFixed(3)} s · ${how}`;
  }

  function jumpToBar() {
    lastLoopSeekMs = Date.now();
    api.seekToRefTime(selected().t - 1.5);
    message.textContent = '';
  }

  function applyBarEdit(next, status) {
    api.applyAnchors(next);
    anchors = next;
    refreshBar();
    if (checkpoints.length) refreshCheckpoints();
    if (taps.length) refreshTaps();
    message.textContent = status;
  }

  function refreshTaps() {
    try {
      tapFit = computeCalibration(taps, anchors, api.fitFn);
      if (!(tapFit.rate > 0) || !Number.isFinite(tapFit.rate)) throw new Error('The tap fit needs a positive rate.');
      tapReport.textContent = fitText(tapFit);
    } catch (error) {
      tapFit = null;
      tapReport.textContent = taps.length ? error.message : '';
    }
    list.replaceChildren();
    for (const [i, entry] of taps.entries()) {
      const row = make('li', '', list);
      const name = barLabel(entry);
      const residualMs = tapFit?.residuals[i] * 1000;
      const residual = Number.isFinite(residualMs) ? ` (${residualMs < 0 ? '' : '+'}${residualMs.toFixed(1)} ms)` : '';
      make('span', `${name} · ${entry.ytTime.toFixed(3)} s${residual}`, row);
      const nudge = (seconds) => {
        entry.ytTime = Math.max(0, entry.ytTime + seconds);
        pendingTap = true;
        refreshTaps();
      };
      button(row, '−25 ms', () => nudge(-0.025), `Nudge ${name} back 25 ms`);
      button(row, '+25 ms', () => nudge(0.025), `Nudge ${name} forward 25 ms`);
      button(row, 'Delete', () => { taps.splice(i, 1); pendingTap = true; refreshTaps(); }, `Delete tap for ${name}`);
    }
  }

  function tap() {
    const { measure, pass } = selected();
    const ytTime = api.getCurrentMediaTime();
    if (!Number.isFinite(ytTime)) throw new Error('A recording time is unavailable.');
    const i = taps.findIndex((entry) => entry.measure === measure && entry.pass === pass);
    taps[i === -1 ? taps.length : i] = { measure, pass, ytTime };
    pendingTap = true;
    message.textContent = '';
    refreshTaps();
  }

  function keydown(event) {
    if (event.key.toLowerCase() !== 't' || event.repeat || event.ctrlKey || event.altKey || event.metaKey ||
        event.target.closest?.('input, textarea, [contenteditable]')) return;
    event.preventDefault();
    run(tap);
  }
  function syncSpeedButtons(rate) {
    for (const [speed, btn] of speedButtons) {
      btn.setAttribute('aria-pressed', String(Math.abs(speed - rate) < 1e-3));
    }
  }
  function setLooping(active) {
    looping = active;
    loopButton.setAttribute('aria-pressed', String(active));
    loopButton.textContent = active ? 'Stop loop' : 'Loop bar (±2 s)';
  }
  function tickLoop() {
    if (!looping) return;
    const media = api.getCurrentMediaTime();
    const ended = api.getPlaybackState?.() === 'ended';
    if (!ended && !Number.isFinite(media)) return;
    const { start, end } = computeLoopBounds(selected().t, currentCalibration(), 1.5, 2.0, api.getDuration?.());
    const nowMs = Date.now();
    if ((ended || media >= end) && nowMs - lastLoopSeekMs >= 500) {
      lastLoopSeekMs = nowMs;
      try {
        api.seekToMediaTime(start);
        if (ended) api.resumePlayback?.();
      } catch {}
    }
  }
  function showDiagnostics() {
    const data = api.getDiagnostics();
    diagnostics.textContent = data ? JSON.stringify(data, null, 2) : 'Load the player to see clock diagnostics.';
    const reported = api.getPlaybackRate?.();
    if (Number.isFinite(reported) && reported > 0) {
      currentSpeed = reported;
      syncSpeedButtons(reported);
    }
  }
  doc.addEventListener('keydown', keydown);
  const timer = setInterval(showDiagnostics, 500);
  const loopTimer = setInterval(tickLoop, 120);
  showTransform();
  refreshCheckpoints(source.fit?.method === 'checkpoints' ? { ...source.fit, ...calibration } : undefined);
  refreshBar();
  refreshTaps();
  showDiagnostics();
  return {
    pin(measure) {
      const i = anchors.findIndex((anchor) => anchor.measure === measure && anchor.pass === 1);
      if (i !== -1) {
        select.value = i;
        refreshBar();
      }
    },
    destroy() {
      clearInterval(timer);
      clearInterval(loopTimer);
      setLooping(false);
      try {
        if (currentSpeed !== 1) api.setPlaybackRate?.(1);
      } catch {}
      doc.removeEventListener('keydown', keydown);
      root.remove();
    },
  };
}
