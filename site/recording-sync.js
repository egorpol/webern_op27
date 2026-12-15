export function resolveAnchors(anchors, timemap) {
  if (!Array.isArray(anchors) || !anchors.length) throw new Error('Expected at least one recording anchor.');
  const endQ = timemap?.at(-1)?.qstamp;
  if (!Number.isFinite(endQ)) throw new Error('The timemap has no finite end position.');
  const positions = new Map(timemap.filter((event) => event.measureOn).map((event) => [event.measureOn, event.qstamp]));
  const seen = new Map();
  let lastT = -Infinity, lastQ = -Infinity;
  const resolved = anchors.map(({ measure, pass, t, how }) => {
    if (!Number.isInteger(pass) || pass < 1) throw new Error(`Invalid repeat pass for ${measure}.`);
    const rawId = pass === 1 ? measure : `${measure}-rend${pass}`;
    if (!seen.has(measure)) seen.set(measure, new Set());
    if (seen.get(measure).has(pass)) throw new Error(`Duplicate anchor for ${rawId}.`);
    seen.get(measure).add(pass);
    const q = positions.get(rawId);
    if (!Number.isFinite(q)) throw new Error(`No measureOn event for ${rawId}.`);
    if (!Number.isFinite(t) || t <= lastT) throw new Error(`Reference times must be finite and strictly increasing at ${rawId}.`);
    if (q <= lastQ) throw new Error(`Score positions must be strictly increasing at ${rawId}.`);
    lastT = t;
    lastQ = q;
    return { measure, pass, rawId, t, q, how };
  });
  return { anchors: resolved, endQ };
}

function checkTransform({ offset, rate }) {
  if (!Number.isFinite(offset) || !Number.isFinite(rate) || rate <= 0) {
    throw new Error('A source needs a finite offset and a finite positive rate.');
  }
}

export function mapReferenceToMedia(refTime, source) {
  checkTransform(source);
  return source.offset + source.rate * refTime;
}

export function mapMediaToReference(mediaTime, source) {
  checkTransform(source);
  return (mediaTime - source.offset) / source.rate;
}

// Index of the last anchor at or before value, clamped to the first anchor.
function anchorIndex(value, anchors, key) {
  let lo = 0, hi = anchors.length;
  while (hi - lo > 1) {
    const mid = Math.floor((lo + hi) / 2);
    if (anchors[mid][key] <= value) lo = mid;
    else hi = mid;
  }
  return lo;
}

export function anchorAtRefTime(refTime, resolved) {
  return resolved[anchorIndex(refTime, resolved, 't')];
}

// Extend the final bar at the slope of the last two anchors. With one anchor
// there is no measured slope, so the position stays at that anchor.
function interpolate(value, anchors, from, to, end) {
  const first = anchors[0], last = anchors.at(-1);
  if (!(value > first[from]) || anchors.length === 1) return first[to];
  if (value === last[from]) return last[to];
  if (value === Infinity) return end;
  const i = Math.min(anchorIndex(value, anchors, from), anchors.length - 2);
  const a = anchors[i], b = anchors[i + 1];
  return Math.min(end, a[to] + (value - a[from]) / (b[from] - a[from]) * (b[to] - a[to]));
}

export function refTimeToQ(refTime, resolved, endQ) {
  return interpolate(refTime, resolved, 't', 'q', Math.max(endQ, resolved.at(-1).q));
}

export function qToRefTime(q, resolved, endQ) {
  return interpolate(Math.min(q, Math.max(endQ, resolved.at(-1).q)), resolved, 'q', 't', Infinity);
}

export function firstPassQ(measureId, resolved) {
  return resolved.find(({ measure, pass }) => measure === measureId && pass === 1)?.q ?? null;
}

export function fitAffineSource(pairs) {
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

function stateSignal() {
  let value = 'idle';
  const listeners = new Set();
  return {
    get value() { return value; },
    emit(next, error) {
      if (value === next && !error) return;
      value = next;
      for (const cb of listeners) cb(next, error);
    },
    onState(cb) { listeners.add(cb); return () => listeners.delete(cb); },
    clear() { listeners.clear(); },
  };
}

export function createMediaElementAdapter({ element, resolveUrl = (url) => url }) {
  const state = stateSignal();
  let lastError = null, bufferingEvents = 0, loaded = false, pendingSeek = null;
  element.preservesPitch = element.mozPreservesPitch = element.webkitPreservesPitch = true;

  function applyPendingSeek() {
    if (pendingSeek === null) return;
    const time = pendingSeek;
    pendingSeek = null;
    element.currentTime = time;
  }

  const events = {
    loadstart: () => state.emit('loading'),
    loadedmetadata: () => {
      applyPendingSeek();
      if (element.paused !== false) state.emit('paused');
    },
    canplay: () => {
      applyPendingSeek();
      state.emit(element.paused ? 'paused' : 'playing');
    },
    play: () => state.emit('playing'),
    playing: () => state.emit('playing'),
    waiting: () => {
      if (state.value !== 'buffering') bufferingEvents++;
      state.emit('buffering');
    },
    seeking: () => { if (element.paused === false) events.waiting(); },
    seeked: () => { if (element.readyState >= 3) events.canplay(); },
    pause: () => state.emit(element.ended ? 'ended' : 'paused'),
    ended: () => state.emit('ended'),
    error: () => {
      lastError = element.error?.message || 'The audio file could not be played.';
      state.emit('error', new Error(lastError));
    },
  };
  const handlers = Object.entries(events).map(([name, cb]) => [name, () => { if (loaded) cb(); }]);
  for (const [name, cb] of handlers) element.addEventListener(name, cb);

  return {
    load(source) {
      const file = source.url || source.file;
      if (source.type !== 'audio' || !file) throw new Error('Expected an audio source with a URL or file.');
      const url = resolveUrl(file, source);
      loaded = false;
      pendingSeek = null;
      element.pause();
      lastError = null;
      bufferingEvents = 0;
      loaded = true;
      state.emit('loading');
      element.src = url;
      element.load?.();
    },
    play: () => element.play(),
    pause: () => element.pause(),
    seek(mediaTime) {
      pendingSeek = null;
      if (typeof element.readyState === 'number' && element.readyState < 1) pendingSeek = mediaTime;
      else element.currentTime = mediaTime;
    },
    currentTime: () => loaded ? (pendingSeek ?? element.currentTime) : null,
    duration: () => element.duration,
    setPlaybackRate(rate) { element.playbackRate = rate; },
    getPlaybackRate: () => element.playbackRate,
    getDiagnostics: () => ({ bufferingEvents, lastError }),
    onState: state.onState,
    destroy() {
      loaded = false;
      pendingSeek = null;
      for (const [name, cb] of handlers) element.removeEventListener(name, cb);
      element.pause();
      element.removeAttribute?.('src');
      element.load?.();
      state.clear();
    },
  };
}

let iframeApiPromise;
function loadYouTubeApi() {
  if (globalThis.YT?.Player) return Promise.resolve(globalThis.YT);
  iframeApiPromise ??= new Promise((resolve, reject) => {
    const script = document.createElement('script');
    const previous = globalThis.onYouTubeIframeAPIReady;
    const cleanup = () => {
      clearTimeout(timeout);
      if (globalThis.onYouTubeIframeAPIReady === ready) {
        if (previous === undefined) delete globalThis.onYouTubeIframeAPIReady;
        else globalThis.onYouTubeIframeAPIReady = previous;
      }
    };
    const fail = () => {
      cleanup();
      script.remove();
      reject(new Error('The YouTube IFrame API could not be loaded.'));
    };
    function ready() {
      try { previous?.(); }
      finally {
        if (globalThis.YT?.Player) {
          cleanup();
          resolve(globalThis.YT);
        } else fail();
      }
    }
    const timeout = setTimeout(fail, 15000);
    globalThis.onYouTubeIframeAPIReady = ready;
    script.src = 'https://www.youtube.com/iframe_api';
    script.async = true;
    script.onerror = fail;
    document.head.append(script);
  }).catch((error) => {
    iframeApiPromise = undefined;
    throw error;
  });
  return iframeApiPromise;
}

const YOUTUBE_ERRORS = {
  2: 'YouTube rejected the video ID or another player parameter.',
  5: 'The YouTube HTML5 player could not play this video.',
  100: 'The YouTube video is unavailable, private, or removed.',
  101: 'YouTube embedding is restricted for this video.',
  150: 'YouTube embedding is restricted for this video.',
  153: 'YouTube requires a referrer to play this embed.',
};
const YOUTUBE_STATES = { '-1': 'idle', 0: 'ended', 1: 'playing', 2: 'paused', 3: 'buffering', 5: 'idle' };

export function createYouTubeAdapter({
  container, host = 'https://www.youtube-nocookie.com', apiLoader = loadYouTubeApi, now = () => performance.now(),
}) {
  const state = stateSignal();
  let player, playerReady, cancelReady, mount, ready = false, destroyed = false, pendingPlaybackRate = null;
  let videoId, requestedId, stalePreviousId, loadToken = 0, transportState = 'idle', pendingSeek = null;
  let lastRawTime = null, lastRawPerfMs = null;
  let tickCount = 0, tickIntervals = [], adEvents = 0, bufferingEvents = 0, lastError = null;
  let cachedIntervals, lastIntervalCount, medianTickMs = 0, maxTickMs = 0;

  function resetClock() {
    lastRawTime = lastRawPerfMs = null;
  }

  function applyPendingPlaybackRate() {
    if (!ready || destroyed || pendingPlaybackRate === null || videoId !== requestedId) return;
    const rate = pendingPlaybackRate;
    pendingPlaybackRate = null;
    player?.setPlaybackRate?.(rate);
    resetClock();
  }

  function publishState() {
    const id = player?.getVideoData?.()?.video_id;
    if (id && id === requestedId) stalePreviousId = undefined;
    const ad = (transportState === 'playing' || transportState === 'buffering') &&
      Boolean(id && requestedId && id !== requestedId && id !== stalePreviousId);
    const next = ad ? 'ad' : transportState;
    if (next !== state.value) {
      if (ad) adEvents++;
      resetClock();
      state.emit(next);
    }
    return next;
  }

  function reportError(error) {
    transportState = 'error';
    lastError = error.message;
    state.emit('error', error);
  }

  function getPlayer() {
    playerReady ??= Promise.resolve().then(() => {
      if (!destroyed) return apiLoader();
    }).then((api) => {
      if (destroyed) return;
      const YT = api ?? globalThis.YT;
      return new Promise((resolve, reject) => {
        const timeout = setTimeout(() => fail(new Error('The YouTube player did not become ready.')), 15000);
        const finish = () => { clearTimeout(timeout); cancelReady = null; };
        function fail(error) { finish(); reject(error); }
        cancelReady = () => { finish(); resolve(); };
        try {
          mount = container.ownerDocument?.createElement('div');
          if (mount) container.append(mount);
          videoId = requestedId;
          stalePreviousId = undefined;
          const pageOrigin = globalThis.location?.origin;
          const origin = /^https?:\/\//.test(pageOrigin) ? pageOrigin : undefined;
          player = new YT.Player(mount ?? container, {
            host, width: '100%', height: '100%', videoId,
            playerVars: { playsinline: 1, rel: 0, enablejsapi: 1, ...(origin ? { origin } : {}) },
            events: {
              onReady: () => {
                ready = !destroyed;
                applyPendingPlaybackRate();
                finish();
                resolve();
              },
              onStateChange: ({ data }) => {
                if (destroyed || transportState === 'error') return;
                const next = YOUTUBE_STATES[data];
                if (!next) return;
                if (next === 'buffering' && transportState !== next) bufferingEvents++;
                transportState = next;
                publishState();
              },
              onPlaybackRateChange: resetClock,
              onError: ({ data }) => {
                if (destroyed) return;
                const error = new Error(`${YOUTUBE_ERRORS[data] || 'The YouTube player reported an error.'} (Code ${data})`);
                reportError(error);
                if (cancelReady) fail(error);
              },
              onAutoplayBlocked: () => {
                if (destroyed) return;
                transportState = 'paused';
                publishState();
              },
            },
          });
        } catch (error) { fail(error); }
      });
    }).catch((error) => {
      player?.destroy?.();
      mount?.remove();
      player = playerReady = undefined;
      throw error;
    });
    return playerReady;
  }

  function getPlaybackRate() {
    return pendingPlaybackRate ?? (ready ? (player?.getPlaybackRate?.() ?? 1) : 1);
  }

  return {
    async load(source) {
      if (source.type !== 'youtube' || !source.id) throw new Error('Expected a YouTube video ID.');
      if (destroyed) throw new Error('The YouTube player has been destroyed.');
      const token = ++loadToken;
      if (videoId && videoId !== source.id) {
        const reportedId = player?.getVideoData?.()?.video_id;
        // A second cue can arrive before the first has replaced the video data.
        if (!stalePreviousId || reportedId !== stalePreviousId) stalePreviousId = videoId;
        pendingPlaybackRate = null;
      }
      requestedId = source.id;
      pendingSeek = null;
      resetClock();
      tickCount = adEvents = bufferingEvents = 0;
      tickIntervals = [];
      lastError = null;
      transportState = 'loading';
      state.emit('loading');
      try {
        const reused = ready;
        await getPlayer();
        if (destroyed || token !== loadToken) return;
        if (reused || videoId !== requestedId) {
          videoId = requestedId;
          player.cueVideoById({ videoId });
        }
        applyPendingPlaybackRate();
        if (transportState === 'loading') {
          transportState = 'idle';
          state.emit('idle');
        }
      } catch (error) {
        if (destroyed || token !== loadToken) return;
        if (lastError !== error.message) reportError(error);
        throw error;
      }
    },
    play: () => { if (ready) player.playVideo(); },
    pause: () => { if (ready) player.pauseVideo(); },
    seek(mediaTime) {
      if (!ready) return;
      const fromRaw = player.getCurrentTime();
      pendingSeek = { mediaTime, fromRaw, until: now() + 1500 };
      resetClock();
      player.seekTo(mediaTime, true);
    },
    currentTime() {
      if (!ready || destroyed || transportState === 'error' || publishState() === 'ad') return null;
      const raw = player.getCurrentTime(), time = now();
      if (pendingSeek) {
        const { mediaTime, fromRaw, until } = pendingSeek;
        const arrived = Number.isFinite(raw) && Math.abs(raw - mediaTime) <= 0.75 &&
          (!Number.isFinite(fromRaw) || Math.abs(mediaTime - fromRaw) < 0.05 || raw !== fromRaw);
        if (time < until && !arrived) return mediaTime;
        pendingSeek = null;
      }
      if (!Number.isFinite(raw)) return null;
      if (state.value !== 'playing') return raw;
      if (raw !== lastRawTime) {
        if (lastRawPerfMs !== null) tickIntervals.push(time - lastRawPerfMs);
        tickCount++;
        lastRawTime = raw;
        lastRawPerfMs = time;
        return raw;
      }
      return raw + Math.min(0.35, Math.max(0, time - lastRawPerfMs) / 1000 * getPlaybackRate());
    },
    duration: () => player?.getDuration?.() ?? NaN,
    setPlaybackRate(rate) {
      if (ready && videoId === requestedId) {
        pendingPlaybackRate = null;
        player?.setPlaybackRate?.(rate);
        resetClock();
      } else {
        pendingPlaybackRate = rate;
      }
    },
    getPlaybackRate,
    getDiagnostics() {
      if (cachedIntervals !== tickIntervals || cachedIntervals.length !== lastIntervalCount) {
        cachedIntervals = tickIntervals;
        lastIntervalCount = tickIntervals.length;
        const sorted = [...tickIntervals].sort((a, b) => a - b);
        const mid = Math.floor(sorted.length / 2);
        medianTickMs = sorted.length ? (sorted[mid] + sorted[Math.floor((sorted.length - 1) / 2)]) / 2 : 0;
        maxTickMs = sorted.at(-1) ?? 0;
      }
      return { tickCount, medianTickMs, maxTickMs, adEvents, bufferingEvents, lastError };
    },
    onState: state.onState,
    destroy() {
      destroyed = true;
      ready = false;
      stalePreviousId = undefined;
      pendingSeek = null;
      cancelReady?.();
      player?.destroy?.();
      mount?.remove();
      state.clear();
    },
  };
}

export function createRecordingSync({
  adapter, onBar, onPosition, onState, onEnd, onError,
  raf = (cb) => requestAnimationFrame(cb), cancelRaf = (id) => cancelAnimationFrame(id),
}) {
  let source, timemap, resolved, endQ, position, lastAnchor, frame;
  let state = 'idle', running = false, ended = false, destroyed = false, operation = 0;

  function update(mediaTime, notifyBar = true) {
    const refTime = mapMediaToReference(mediaTime, source);
    const q = refTimeToQ(refTime, resolved, endQ);
    const anchor = anchorAtRefTime(refTime, resolved);
    position = { q, refTime, mediaTime, measure: anchor.measure, pass: anchor.pass };
    if (notifyBar && anchor !== lastAnchor) {
      lastAnchor = anchor;
      onBar?.(anchor.measure, anchor.pass, position);
    }
    onPosition?.(q, position);
    return position;
  }

  const clockBlocked = () => state === 'ad' || state === 'buffering' || state === 'loading' || state === 'error';

  function sample() {
    const time = adapter.currentTime();
    if (!clockBlocked() && Number.isFinite(time)) return update(time);
    return position;
  }

  function cancelFrame() {
    if (frame) cancelRaf(frame.id);
    frame = null;
  }

  function poll() {
    if (!running || frame) return;
    const job = {};
    frame = job;
    job.id = raf(() => {
      if (frame !== job) return;
      frame = null;
      if (!running) return;
      // Reading the clock also checks for an ad ending while buffering or playing.
      sample();
      poll();
    });
  }

  function reportError(error) {
    running = false;
    cancelFrame();
    onError?.(error);
  }

  const unsubscribe = adapter.onState((next, error) => {
    if (destroyed || !source) return;
    state = next;
    const reachedEnd = next === 'ended' && running && !ended;
    if (next === 'playing') {
      if (!running) ended = false;
      running = true;
      poll();
    } else if (['paused', 'ended', 'idle', 'error'].includes(next)) {
      running = false;
      cancelFrame();
    }
    onState?.(next, error);
    if (reachedEnd) {
      ended = true;
      onEnd?.();
    }
    if (next === 'error') reportError(error ?? new Error(adapter.getDiagnostics?.().lastError || 'Recording playback failed.'));
  });

  function seek(mediaTime, notifyBar = true) {
    if (!source || !Number.isFinite(mediaTime)) throw new Error('Expected a loaded source and a finite seek time.');
    const duration = adapter.duration();
    const target = Math.max(0, Number.isFinite(duration) && duration > 0 ? Math.min(mediaTime, duration) : mediaTime);
    adapter.seek(target);
    lastAnchor = null;
    return notifyBar && state === 'ad' ? position : update(target, notifyBar);
  }

  function start() {
    const token = ++operation;
    running = true;
    ended = false;
    const failed = (error) => {
      if (token === operation && !destroyed) {
        state = 'error';
        onState?.(state, error);
        reportError(error);
      }
    };
    try {
      const result = adapter.play();
      if (running) sample();
      poll();
      return result?.catch(failed);
    } catch (error) { failed(error); }
  }

  function playFrom(q) {
    seek(mapReferenceToMedia(qToRefTime(q, resolved, endQ), source));
    return start();
  }

  function currentMediaTime() {
    const time = source ? adapter.currentTime() : null;
    return Number.isFinite(time) ? time : null;
  }

  return {
    load({ anchors, timemap: nextTimemap, source: nextSource }) {
      checkTransform(nextSource);
      ({ anchors: resolved, endQ } = resolveAnchors(anchors, nextTimemap));
      timemap = nextTimemap;
      ++operation;
      running = false;
      cancelFrame();
      source = { ...nextSource };
      state = 'idle';
      position = lastAnchor = null;
      ended = false;
      return adapter.load(source);
    },
    playFrom,
    playFromMeasure(measureId) {
      const q = firstPassQ(measureId, resolved);
      if (q === null) throw new Error(`No first-pass recording anchor for ${measureId}.`);
      return playFrom(q);
    },
    pause() {
      ++operation;
      const paused = source ? sample() : null;
      running = false;
      cancelFrame();
      adapter.pause();
      return paused && { ...paused };
    },
    resume() { if (source) return start(); },
    stop(q = 0) {
      ++operation;
      running = false;
      cancelFrame();
      adapter.pause();
      if (source) seek(mapReferenceToMedia(qToRefTime(q, resolved, endQ), source), false);
    },
    seekToMediaTime: seek,
    currentMediaTime,
    currentRefTime() {
      const time = currentMediaTime();
      return time === null ? null : mapMediaToReference(time, source);
    },
    setAnchors(nextAnchors, nextTimemap = timemap) {
      ({ anchors: resolved, endQ } = resolveAnchors(nextAnchors, nextTimemap));
      timemap = nextTimemap;
      lastAnchor = null;
      if (source) sample();
    },
    setSourceTransform(transform) {
      checkTransform(transform);
      if (!source) throw new Error('Load a recording before setting its transform.');
      const { offset, rate } = transform;
      Object.assign(source, { offset, rate });
      sample();
    },
    setPlaybackRate(rate) {
      if (!Number.isFinite(rate) || rate <= 0) throw new Error('Playback speed must be a finite positive number.');
      adapter.setPlaybackRate?.(rate);
    },
    getPlaybackRate: () => adapter.getPlaybackRate?.() ?? 1,
    getDuration: () => adapter.duration?.() ?? NaN,
    getState: () => state,
    getDiagnostics: () => adapter.getDiagnostics(),
    destroy() {
      destroyed = true;
      running = false;
      cancelFrame();
      unsubscribe?.();
      adapter.destroy();
      source = null;
    },
  };
}
