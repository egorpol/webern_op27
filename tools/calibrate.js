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

export function computeCalibration(taps, anchors, fitFn = fitAffineSource) {
  const byMeasure = new Map();
  for (const { measure, pass, t } of anchors) {
    if (!byMeasure.has(measure)) byMeasure.set(measure, new Map());
    byMeasure.get(measure).set(pass, t);
  }
  const pairs = taps.map(({ measure, pass, ytTime }) => {
    const refTime = byMeasure.get(measure)?.get(pass);
    if (!Number.isFinite(refTime)) throw new Error(`No anchor for ${measure}, pass ${pass}.`);
    if (!Number.isFinite(ytTime)) throw new Error('Tap times must be finite.');
    return { refTime, mediaTime: ytTime };
  });
  return { ...fitFn(pairs), taps: taps.map(({ measure, pass, ytTime }) => ({ measure, pass, ytTime })) };
}

export function applyCalibrationToRecording(recordingJson, movement, calibration) {
  const copy = structuredClone(recordingJson);
  const source = copy.movements?.[movement]?.sources?.[0];
  if (!source) throw new Error(`Movement ${movement} has no source to calibrate.`);
  const { offset, rate, n, maxResidual, taps } = calibration;
  Object.assign(source, { offset, rate, fit: { n, maxResidual, taps: structuredClone(taps) } });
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
    element.addEventListener('click', action);
    return element;
  };
  const { anchors, movement } = api;
  const taps = (api.getRecording().movements[movement].sources[0].fit?.taps ?? []).map((tap) => ({ ...tap }));
  const barLabel = ({ measure, pass }) => `Bar ${api.getMeasureNumber(measure) ?? measure}${pass > 1 ? ` (pass ${pass})` : ''}`;

  const root = make('section', '', container);
  root.dataset.calibrateRoot = '';
  make('h2', 'Recording calibration', root);
  const label = make('label', 'Target bar ', root);
  const select = make('select', '', label);
  for (const [i, anchor] of anchors.entries()) make('option', barLabel(anchor), select).value = i;
  const controls = make('div', '', root);
  controls.className = 'calibration-controls';
  button(controls, 'Tap bar now', tap);
  button(controls, 'Jump −3 s', () => {
    const time = api.getCurrentMediaTime();
    if (Number.isFinite(time)) api.seekToMediaTime(Math.max(0, time - 3));
    else message.textContent = 'Load the player to seek.';
  });
  const list = make('ul', '', root);
  const report = make('output', '', root);
  report.setAttribute('aria-live', 'polite');
  const actions = make('div', '', root);
  actions.className = 'calibration-controls';
  const apply = button(actions, 'Apply live', () => {
    try {
      api.applyCalibration(calibration);
      message.textContent = 'Calibration applied.';
    } catch (error) { message.textContent = error.message; }
  });
  const download = button(actions, 'Download JSON', () => {
    const output = applyCalibrationToRecording(api.getRecording(), movement, calibration);
    const url = URL.createObjectURL(new Blob([JSON.stringify(output, null, 2) + '\n'], { type: 'application/json' }));
    const link = make('a');
    link.href = url;
    link.download = api.filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  const message = make('p', '', root);
  message.setAttribute('role', 'status');
  const details = make('details', '', root);
  make('summary', 'Clock diagnostics', details);
  const diagnostics = make('pre', '', details);
  let calibration;

  function refreshFit() {
    try {
      calibration = computeCalibration(taps, anchors, api.fitFn);
      const { offset, rate, n, maxResidual } = calibration;
      const status = maxResidual <= 0.08 ? 'within 80 ms' : 'above 80 ms';
      report.textContent = `Offset ${offset.toFixed(4)} s · Rate ${rate.toFixed(6)} · n = ${n} · Max residual ${(maxResidual * 1000).toFixed(1)} ms (${status})`;
    } catch (error) {
      calibration = null;
      report.textContent = error.message;
    }
    apply.disabled = download.disabled = !calibration || !Number.isFinite(calibration.rate) || calibration.rate <= 0;
    for (const [i, entry] of taps.entries()) {
      const residualMs = calibration?.residuals?.[i] * 1000;
      const residual = Number.isFinite(residualMs) ? ` (${residualMs < 0 ? '' : '+'}${residualMs.toFixed(1)} ms)` : '';
      list.children[i].firstElementChild.textContent = `${barLabel(entry)} · ${entry.ytTime.toFixed(3)} s${residual}`;
    }
  }

  function refresh() {
    list.replaceChildren();
    for (const [i, entry] of taps.entries()) {
      const row = make('li', '', list);
      const name = barLabel(entry);
      make('span', '', row);
      const nudge = (seconds) => {
        entry.ytTime = Math.max(0, entry.ytTime + seconds);
        message.textContent = '';
        refreshFit();
      };
      button(row, '−25 ms', () => nudge(-0.025), `Nudge ${name} back 25 ms`);
      button(row, '+25 ms', () => nudge(0.025), `Nudge ${name} forward 25 ms`);
      button(row, 'Delete', () => { taps.splice(i, 1); refresh(); }, `Delete tap for ${name}`);
    }
    refreshFit();
  }

  function tap() {
    const { measure, pass } = anchors[Number(select.value)];
    const ytTime = api.getCurrentMediaTime();
    if (!Number.isFinite(ytTime)) {
      message.textContent = 'A recording time is unavailable.';
      return;
    }
    const i = taps.findIndex((entry) => entry.measure === measure && entry.pass === pass);
    if (i === -1) taps.push({ measure, pass, ytTime });
    else taps[i].ytTime = ytTime;
    message.textContent = '';
    refresh();
  }

  function keydown(event) {
    if (event.key.toLowerCase() !== 't' || event.repeat || event.ctrlKey || event.altKey || event.metaKey ||
        event.target.closest?.('input, textarea, [contenteditable]')) return;
    event.preventDefault();
    tap();
  }
  function showDiagnostics() {
    const data = api.getDiagnostics();
    diagnostics.textContent = data ? JSON.stringify(data, null, 2) : 'Load the player to see clock diagnostics.';
  }
  doc.addEventListener('keydown', keydown);
  const timer = setInterval(showDiagnostics, 500);
  refresh();
  showDiagnostics();
  return {
    pin(measure) {
      const i = anchors.findIndex((anchor) => anchor.measure === measure && anchor.pass === 1);
      if (i !== -1) select.value = i;
    },
    destroy() {
      clearInterval(timer);
      doc.removeEventListener('keydown', keydown);
      root.remove();
    },
  };
}
