#!/usr/bin/env python3
"""Headless check of the viewer's MIDI and recording playback against a local build.

Drives the real page: Verovio, the player libraries, the piano samples and the
scan come from the network. The expected tempo is worked out from the printed
mark (@mm, @mm.unit, @mm.dots), not from @midi.bpm, so a wrong MIDI tempo fails.
An analyser on the audio output checks that sound comes out; nobody has listened.
The grace-note timing the viewer reports is worked out again here from Verovio's
own MIDI and time map, by a different route from the viewer's. Recording mode is
checked against the published YouTube consent gate (never contacting YouTube)
and against a generated silent WAV served with a temporary copy of the site.

Needs Playwright and its browsers. Exit code 1 if any check fails.

Usage: python scripts/check_site.py [--site DIR] [--browser chromium|firefox] [--screenshot PNG]
       --site checks a finished build instead of building into a temporary folder.
"""
from __future__ import annotations

import argparse
import base64
import functools
import http.server
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
import xml.etree.ElementTree as ET
from pathlib import Path

import mido
import verovio
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
MEI = "{http://www.music-encoding.org/ns/mei}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
MOVEMENTS = ("I", "II", "III")
UNIT_WORDS = {"2": "half", "4": "quarter", "8": "eighth"}
MIDI_NOTES = {"I": 311, "II": 178, "III": 364}
MIDI_NOTES_NO_REPEATS = 90
GRACE_MS = 70  # GRACE_MS in site/viewer.js
GRACE_KEYS = ("graces", "graceMains", "graceCuts", "graceSkipped")
# Heard-from-the-output floor: well above the silence of a muted build (0), well below a piano note.
SOUND_PEAK = 0.01
YOUTUBE_HOST_RE = re.compile(r"youtube(?:-nocookie)?\.com|ytimg\.com|googlevideo\.com", re.I)
SILENT_RECORDING_ID = "test-silent-audio"
SILENT_WAV_NAME = "test-silent.wav"
SILENT_WAV_SECONDS = 185.0
SILENT_TEST_SOURCES = {
    "I": {"type": "audio", "file": SILENT_WAV_NAME, "offset": 1.25, "rate": 1.05},
    "II": {"type": "audio", "file": SILENT_WAV_NAME, "offset": -3.194, "rate": 1.0},
    "III": {"type": "audio", "file": SILENT_WAV_NAME, "offset": -2.076, "rate": 1.0},
}
# Every node that reaches the speakers also feeds one analyser, sampled for its peak.
AUDIO_TAP = """
(() => {
  const connect = AudioNode.prototype.connect;
  const taps = new WeakMap(); // Tone makes a context of its own at load, so one analyser per context.
  window.__peak = 0;
  AudioNode.prototype.connect = function (target, ...rest) {
    const context = this.context;
    if (target === context?.destination) {
      if (!taps.has(context)) {
        const analyser = context.createAnalyser();
        analyser.fftSize = 2048;
        const data = new Float32Array(analyser.fftSize);
        setInterval(() => {
          analyser.getFloatTimeDomainData(data);
          for (const value of data) window.__peak = Math.max(window.__peak, Math.abs(value));
        }, 20);
        taps.set(context, analyser);
      }
      connect.call(this, taps.get(context));
    }
    return connect.call(this, target, ...rest);
  };
})();
"""
RATE = """async () => {
  const player = document.getElementById('player');
  const [q, t] = [Number(player.dataset.position), performance.now()];
  await new Promise((resolve) => setTimeout(resolve, 2000));
  return (Number(player.dataset.position) - q) / ((performance.now() - t) / 60000);
}"""
WATCH_BARS = """() => {
  const player = document.getElementById('player');
  window.__bars = [];
  window.__watch?.disconnect();
  window.__watch = new MutationObserver(() => {
    const n = player.dataset.measure;
    if (n && window.__bars.at(-1) !== n) window.__bars.push(n);
  });
  window.__watch.observe(player, { attributes: true, attributeFilter: ['data-measure'] });
}"""
PLAYING_FILL = """() => {
  const note = document.querySelector('#score .is-playing');
  const wanted = document.createElement('i');
  wanted.style.color = 'var(--playing)';
  document.body.append(wanted);
  const colour = getComputedStyle(wanted).color;
  wanted.remove();
  return note && getComputedStyle(note).fill === colour;
}"""


def printed_tempo(movement: str) -> tuple[float, str, str]:
    """Quarter notes per minute by the printed mark, the viewer's wording, the last bar."""
    root = ET.parse(ROOT / f"mei/webern-op27-{movement}.mei").getroot()
    tempo = next(t for t in root.find(f"{MEI}music").iter(f"{MEI}tempo") if t.get("mm"))
    mm, unit, dots = float(tempo.get("mm")), tempo.get("mm.unit"), int(tempo.get("mm.dots", 0))
    bars = [m.get("n") for m in root.iter(f"{MEI}measure")]
    mark = f"{'dotted ' if dots else ''}{UNIT_WORDS[unit]} ca {tempo.get('mm')}"
    return mm * 4 / int(unit) * (2 - 2 ** -dots), mark, bars[-1]


def expected_graces(movement: str, repeats: bool = True) -> dict[str, str]:
    """The viewer's data-grace* values, from Verovio 6.4.1's MIDI and time map.

    The viewer finds bar starts in the MEI layers and main notes by id; here a bar
    start is a time-map measureOn and the main notes are the notes that start where
    Verovio's grace ends. Every grace then lasts GRACE_MS and ends on the beat.
    """
    path = ROOT / f"mei/webern-op27-{movement}.mei"
    verovio.enableLog(False)
    toolkit = verovio.toolkit()
    toolkit.setOptions({"expandNever": not repeats})
    toolkit.loadFile(str(path))
    midi = mido.MidiFile(file=io.BytesIO(base64.b64decode(toolkit.renderToMIDI())))
    ppq, notes, tempos = midi.ticks_per_beat, [], []
    for track in midi.tracks:
        tick, sounding = 0, {}
        for message in track:
            tick += message.time
            if message.type == "set_tempo":
                tempos.append(message.tempo)
            elif message.type == "note_on" and message.velocity:
                sounding.setdefault(message.note, []).append(tick)
            elif message.type in ("note_on", "note_off") and sounding.get(message.note):
                start = sounding[message.note].pop(0)
                notes.append([start, tick - start, message.note])
    assert len(set(tempos)) == 1, tempos  # one tempo per movement in this edition
    length = round(GRACE_MS * 60e6 / tempos[0] * ppq / 60000)
    timemap = toolkit.renderToTimemap({"includeMeasures": True})
    bar_starts = {e["qstamp"] for e in timemap if "measureOn" in e}
    ids = {n.get(XML_ID) for n in ET.parse(path).iter(f"{MEI}note") if n.get("grace")}
    found = []
    for event in timemap:
        for raw in event.get("on", []):
            if raw.split("-rend")[0] in ids:
                pitch = toolkit.getMIDIValuesForElement(raw.split("-rend")[0])["pitch"]
                [note] = [n for n in notes if n[2] == pitch and abs(n[0] - event["qstamp"] * ppq) < 1]
                found.append((note, event["qstamp"] in bar_starts))
    graces = [n for n, _ in found]
    others = [n for n in notes if all(n is not g for g in graces)]
    result = {key: [] for key in GRACE_KEYS[:3]}
    for note, bar_start in found:
        end = note[0] + note[1]
        mains = [n for n in others if end <= n[0] <= end + 1]
        beat = note[0] if bar_start else min(n[0] for n in mains)
        result["graces"].append((beat - length, length, note[2]))
        if bar_start:
            result["graceMains"] += [(beat, n[0] + n[1] - beat, n[2]) for n in mains]
        held = [n for n in others if n[2] == note[2] and n[0] < beat - length < n[0] + n[1]]
        result["graceCuts"] += [(n[0], beat - length - n[0], n[2]) for n in held]
    out = {key: " ".join(f"{t}/{d}/{p}" for t, d, p in sorted(value)) for key, value in result.items()}
    return {**out, "graceSkipped": "0"}


def check_graces(view: Viewer, check: Checks, label: str, expected: dict[str, str]) -> None:
    for key in GRACE_KEYS:
        got = view.data(key)
        check(f"{label}: {key} as worked out from Verovio", got == expected[key], f"{got!r}, expected {expected[key]!r}")


class Checks:
    def __init__(self) -> None:
        self.failed: list[str] = []
        self.count = 0

    def __call__(self, label: str, ok: bool, detail: object = "") -> bool:
        self.count += 1
        print(f"{'pass' if ok else 'FAIL'}  {label}{f'  ({detail})' if detail != '' else ''}", flush=True)
        if not ok:
            self.failed.append(label)
        return ok


class Viewer:
    def __init__(self, page, check: Checks) -> None:
        self.page = page
        self.check = check

    def data(self, key: str) -> str:
        return self.page.evaluate("(k) => document.getElementById('player').dataset[k]", key)

    def wait(self, label: str, condition: str, timeout: int = 15000, arg=None) -> bool:
        try:
            self.page.wait_for_function(condition, arg=arg, timeout=timeout)
            return True
        except PlaywrightTimeout:
            return self.check(label, False, "timed out")

    def state(self, value: str, timeout: int = 15000) -> bool:
        return self.wait(f"player reaches {value}", "(s) => document.getElementById('player').dataset.state === s", timeout, value)

    def open(self, movement: str) -> None:
        self.page.click(f'.tabs button[data-mvt="{movement}"]')
        self.wait(f"movement {movement} opens", "(m) => document.getElementById('player').dataset.movement === m", arg=movement)
        self.page.wait_for_selector("#score svg")

    def set_tempo(self, percent: int) -> None:
        self.page.fill("#tempo-number", str(percent))
        self.page.press("#tempo-number", "Enter")

    def peak(self) -> float:
        return self.page.evaluate("() => { const p = window.__peak; window.__peak = 0; return p; }")

    def silent_after_stop(self) -> float:
        self.page.wait_for_timeout(300)
        self.peak()
        self.page.wait_for_timeout(300)
        return self.peak()


def check_movement(view: Viewer, check: Checks, movement: str) -> None:
    page = view.page
    bpm, mark, last = printed_tempo(movement)
    view.open(movement)
    check(f"{movement}: tempo note gives the printed mark", page.inner_text("#tempo-base") == f"100 % = {mark}", page.inner_text("#tempo-base"))
    check(f"{movement}: Repeats shows in II only", page.is_visible("#repeats-label") == (movement == "II"))
    view.peak()
    page.click("#play")
    if not view.state("playing", 60000):
        return
    check(f"{movement}: MIDI tempo is the printed tempo", abs(float(view.data("bpm")) - bpm) < 0.01, f"{view.data('bpm')}, printed {bpm:g}")
    check(f"{movement}: MIDI note count", view.data("midiNotes") == str(MIDI_NOTES[movement]), view.data("midiNotes"))
    check_graces(view, check, movement, expected_graces(movement))
    first = page.inner_text("#player-position")
    check(f"{movement}: position counts to the last printed bar", first.endswith(f" / {last}"), first)
    if view.wait(f"{movement}: notes light up", "() => document.querySelector('#score .is-playing')"):
        check(f"{movement}: sounding notes take the playing colour", page.evaluate(PLAYING_FILL))
    # The first note lights up before the sound starts: the position holds for the player's look-ahead.
    view.wait(f"{movement}: position moves", "() => Number(document.getElementById('player').dataset.position) > 0.05")
    rate = page.evaluate(RATE)
    check(f"{movement}: position runs at the printed tempo", abs(rate - bpm) / bpm < 0.05, f"{rate:.1f} quarters a minute, printed {bpm:g}")
    peak = view.peak()
    check(f"{movement}: sound reaches the output", peak > SOUND_PEAK, f"peak {peak:.3f}")
    page.click("#stop")
    view.state("idle")
    check(f"{movement}: Stop returns to the start", float(view.data("position")) == 0 and not page.query_selector("#score .is-playing"), view.data("position"))
    silent = view.silent_after_stop()
    check(f"{movement}: silent after Stop", silent < SOUND_PEAK / 10, f"peak {silent:.4f}")


def check_repeats(view: Viewer, check: Checks) -> None:
    """Movement II played through with and without its repeats, at double speed."""
    page = view.page
    view.open("II")
    view.set_tempo(200)
    for repeats, notes, jumps in ((True, MIDI_NOTES["II"], 2), (False, MIDI_NOTES_NO_REPEATS, 0)):
        page.set_checked("#repeats", repeats)
        page.evaluate(WATCH_BARS)
        page.click("#play")
        view.state("playing", 60000)
        label = "with repeats" if repeats else "without repeats"
        check(f"II {label}: note count", view.data("midiNotes") == str(notes), view.data("midiNotes"))
        check_graces(view, check, f"II {label}", expected_graces("II", repeats))
        check(f"II {label}: double tempo applies", abs(float(view.data("bpm")) - 320) < 0.01, view.data("bpm"))
        view.state("idle", 40000)  # the end of the movement stops by itself
        bars = page.evaluate("() => window.__bars")
        played = [int(n) for n in bars[: len(bars) - bars[::-1].index("22")]] if "22" in bars else []
        back = sum(b < a for a, b in zip(played, played[1:]))
        check(f"II {label}: plays to bar 22 with {jumps} backward jumps", bool(played) and back == jumps, f"{back}; bars {played[:4]}…")
    page.set_checked("#repeats", True)
    view.set_tempo(100)


def check_turn_and_controls(view: Viewer, check: Checks, screenshot: str | None) -> None:
    page = view.page
    view.open("I")
    page.click("#scan-show")
    page.wait_for_selector("#zones rect", state="attached", timeout=30000)
    view.set_tempo(200)
    page.evaluate("location.hash = '#I/18'")
    view.wait("bar 18 pins", "() => document.getElementById('status').textContent.includes('bar 18')")
    start_label = page.inner_text("#page-label")
    page.click("#play")
    view.state("playing", 60000)
    turned = view.wait("page turns with the music", "(s) => document.getElementById('page-label').textContent !== s", 15000, start_label)
    if turned:
        check("page turn follows the music", True, page.inner_text("#page-label"))
    # The zones are rebuilt after the turn, once the next page of the scan is drawn.
    if view.wait("playing bar shows on the scan", "() => document.querySelectorAll('#zones rect.is-playing').length === 1", 20000):
        check("scan marks the playing bar", True)
    if screenshot:
        page.screenshot(path=screenshot)
    page.evaluate("document.activeElement?.blur()")
    page.keyboard.press("Space")
    view.state("paused")
    paused = float(view.data("position"))
    page.wait_for_timeout(400)
    check("Space pauses", float(view.data("position")) == paused, paused)
    page.keyboard.press("Space")
    view.state("playing")
    page.wait_for_timeout(600)
    check("Space resumes from the same place", paused < float(view.data("position")) < paused + 4, view.data("position"))
    page.click("#stop")
    view.state("idle")
    check("Stop turns back to the starting page", page.inner_text("#page-label") == start_label, page.inner_text("#page-label"))

    page.click("#play")
    view.state("playing")
    page.click('.tabs button[data-mvt="III"]')
    view.wait("movement III opens", "() => document.getElementById('player').dataset.movement === 'III'")
    check("changing movement stops playback", view.data("state") == "idle" and view.data("position") == "0", view.data("state"))
    silent = view.silent_after_stop()
    check("silent after changing movement", silent < SOUND_PEAK / 10, f"peak {silent:.4f}")

    page.click("#play")
    view.state("playing")
    page.uncheck("#playback")
    check("switching Playback off stops and hides the player", view.data("state") == "idle" and page.is_hidden("#player"))
    page.check("#playback")
    view.set_tempo(150)
    page.uncheck("#repeats") if page.is_visible("#repeats") else page.evaluate("document.getElementById('repeats').click()")
    page.reload()
    page.wait_for_selector("#score svg")
    check("settings survive a reload", page.is_checked("#playback") and page.input_value("#tempo-number") == "150" and not page.is_checked("#repeats"))
    keys = page.evaluate("Object.keys(localStorage)")
    check("storage keys are this edition's", all(k.startswith("webern-op27-") for k in keys), ", ".join(sorted(k.removeprefix("webern-op27-") for k in keys)))


class RangeQuiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def end_headers(self) -> None:
        self.send_header("Accept-Ranges", "bytes")
        super().end_headers()

    def do_GET(self) -> None:
        rng = self.headers.get("Range")
        if not rng or not rng.startswith("bytes="):
            super().do_GET()
            return
        path = Path(self.translate_path(self.path))
        if not path.is_file():
            super().do_GET()
            return
        raw_spec = rng.removeprefix("bytes=").strip()
        if "," in raw_spec or "-" not in raw_spec:
            super().do_GET()
            return
        start_s, end_s = raw_spec.split("-", 1)
        size = path.stat().st_size
        try:
            if start_s == "":
                length = int(end_s)
                if length <= 0:
                    raise ValueError
                start = max(0, size - length)
                end = size - 1
            else:
                start = int(start_s)
                end = int(end_s) if end_s else size - 1
        except ValueError:
            super().do_GET()
            return
        if start < 0 or start >= size or end < start:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        end = min(end, size - 1)
        count = end - start + 1
        with path.open("rb") as fh:
            fh.seek(start)
            chunk = fh.read(count)
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(str(path)))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(len(chunk)))
        self.end_headers()
        self.wfile.write(chunk)


def _write_silent_wav(path: Path, duration_s: float = SILENT_WAV_SECONDS, sample_rate: int = 8000) -> None:
    frames = int(round(duration_s * sample_rate))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * frames)


def _prepare_recording_test_site(source_site: Path, dest_site: Path) -> dict:
    shutil.copytree(source_site, dest_site)
    recordings_dir = dest_site / "recordings"
    recordings_dir.mkdir(parents=True, exist_ok=True)
    source_json = recordings_dir / "loriod-1961.json"
    if not source_json.is_file():
        source_json = ROOT / "site/recordings/loriod-1961.json"
    base = json.loads(source_json.read_text(encoding="utf-8"))
    _write_silent_wav(recordings_dir / SILENT_WAV_NAME)
    test_rec = {
        "recording": {"performer": "Silent Test Recording", "year": 1961, "label": "Synthetic WAV"},
        "movements": {
            mvt: {
                "anchors": base["movements"][mvt]["anchors"],
                "sources": [SILENT_TEST_SOURCES[mvt]],
            }
            for mvt in MOVEMENTS
        },
    }
    rec_rel = f"recordings/{SILENT_RECORDING_ID}.json"
    (dest_site / rec_rel).write_text(json.dumps(test_rec, indent=2) + "\n", encoding="utf-8")
    index_path = recordings_dir / "index.json"
    catalog = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {"recordings": []}
    catalog["recordings"] = [e for e in catalog["recordings"] if e.get("id") != SILENT_RECORDING_ID]
    catalog["recordings"].append({"id": SILENT_RECORDING_ID, "label": "Silent test audio", "file": rec_rel})
    index_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    return test_rec


def _anchor_media_time(test_rec: dict, movement: str, measure_id: str, pass_num: int, pad_s: float) -> float:
    mvt = test_rec["movements"][movement]
    src = mvt["sources"][0]
    anchor = next(a for a in mvt["anchors"] if a["measure"] == measure_id and a["pass"] == pass_num)
    return float(src["offset"]) + float(src["rate"]) * float(anchor["t"]) + pad_s


def check_youtube_consent(view: Viewer, check: Checks, requests: list[str]) -> None:
    page = view.page
    if not page.is_checked("#playback"):
        page.check("#playback")
    view.open("II")
    page.select_option("#playback-source", "loriod-1961")
    view.wait("recording consent gate shows", "() => !document.getElementById('recording-consent-box').hidden && document.getElementById('player').dataset.source === 'recording'")
    check(
        "YouTube recording mode gates embed behind consent with terms and privacy links",
        page.is_visible("#recording-panel")
        and page.is_visible("#recording-consent-box")
        and page.is_visible("#recording-privacy")
        and page.is_hidden("#recording-yt")
        and page.locator("#recording-consent-box a[href='https://www.youtube.com/t/terms']").count() == 1
        and page.locator("#recording-consent-box a[href='https://policies.google.com/privacy']").count() == 1
        and page.locator("#recording-privacy a[href='https://www.youtube.com/t/terms']").count() == 1
        and page.locator("#recording-privacy a[href='https://policies.google.com/privacy']").count() == 1,
    )
    check(
        "YouTube recording mode disables tempo and forces repeats",
        page.is_disabled("#tempo")
        and page.is_disabled("#tempo-number")
        and page.is_hidden("#repeats-label")
        and page.is_hidden("#player-note")
        and view.data("repeats") == "true",
    )
    credit = page.inner_text("#recording-credit")
    check("YouTube recording mode credits performer via YouTube", "Yvonne Loriod" in credit and "via YouTube" in credit, credit)
    yt_reqs = [u for u in requests if YOUTUBE_HOST_RE.search(u)]
    check("no YouTube requests before consent", not yt_reqs, yt_reqs[:2] or "")
    page.select_option("#playback-source", "midi")
    view.wait("switching back to MIDI restores source", "() => document.getElementById('player').dataset.source === 'midi'")
    check(
        "switching back to MIDI restores controls",
        not page.is_disabled("#tempo") and page.is_visible("#repeats-label") and page.is_hidden("#recording-panel"),
    )


def check_recording_playback(browser, site: Path, check: Checks) -> None:
    with tempfile.TemporaryDirectory() as folder:
        rec_site = Path(folder) / "site"
        test_rec = _prepare_recording_test_site(site, rec_site)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(RangeQuiet, directory=str(rec_site)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        context = browser.new_context(viewport={"width": 1400, "height": 900})
        page = context.new_page()
        page.add_init_script(
            """(() => {
              window.__audioContexts = 0;
              for (const name of ['AudioContext', 'webkitAudioContext']) {
                const Orig = window[name];
                if (!Orig) continue;
                window[name] = function (...args) {
                  window.__audioContexts += 1;
                  return new Orig(...args);
                };
              }
            })();"""
        )
        errors: list[str] = []
        requests: list[str] = []
        page.on("console", lambda m: errors.append(m.text[:200]) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)[:200]))
        page.on("request", lambda r: requests.append(r.url))
        try:
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/#II")
            page.wait_for_selector("#score svg", timeout=60000)
            hooked_midi = page.evaluate(
                """() => {
                  const proto = window.verovio?.toolkit?.prototype;
                  if (!proto || typeof proto.renderToMIDI !== 'function') return false;
                  window.__midiRenders = 0;
                  const orig = proto.renderToMIDI;
                  proto.renderToMIDI = function (...args) {
                    window.__midiRenders += 1;
                    return orig.apply(this, args);
                  };
                  return true;
                }"""
            )
            check("recording mode: instrumented Verovio renderToMIDI", hooked_midi)
            view = Viewer(page, check)
            page.check("#playback")
            # Turn MIDI repeats OFF first so the Movement II recording test proves recording mode overrides it.
            page.uncheck("#repeats")
            check("recording setup: MIDI repeats disabled before switching to recording", not page.is_checked("#repeats") and view.data("repeats") == "false")
            view.wait(
                "silent test recording appears in selector",
                "(id) => [...document.querySelectorAll('#playback-source option')].some(o => o.value === id)",
                arg=SILENT_RECORDING_ID,
            )
            page.select_option("#playback-source", SILENT_RECORDING_ID)
            view.wait(
                "silent WAV recording cues ready on II",
                "() => document.getElementById('player').dataset.source === 'recording' && document.getElementById('player').dataset.state === 'idle' && document.getElementById('recording-status').textContent === 'Ready to play.'",
            )
            check(
                "recording audio mode skips YouTube consent, disables tempo, and forces repeats on",
                page.is_visible("#recording-panel")
                and page.is_hidden("#recording-consent-box")
                and page.is_hidden("#recording-privacy")
                and page.is_disabled("#tempo")
                and page.is_hidden("#repeats-label")
                and view.data("repeats") == "true"
                and view.data("midiRenders") == "0",
            )

            def seek_and_check(movement: str, measure_id: str, bar_n: str, pass_num: int, pad_s: float, label: str) -> None:
                media_t = _anchor_media_time(test_rec, movement, measure_id, pass_num, pad_s)
                page.evaluate("(t) => { document.getElementById('recording-audio').currentTime = t; }", media_t)
                reached = view.wait(
                    f"{label}: player reaches bar {bar_n} pass {pass_num}",
                    "([n, p]) => document.getElementById('player').dataset.measure === n && document.getElementById('player').dataset.pass === p",
                    timeout=10000,
                    arg=[bar_n, str(pass_num)],
                )
                if not reached:
                    return
                lit = page.evaluate(
                    "(id) => ({ bars: document.querySelectorAll('#score rect.measure-box.is-playing-bar').length, target: Boolean(document.querySelector(`#score g.measure#${CSS.escape(id)} > rect.measure-box.is-playing-bar`)), notes: document.querySelectorAll('#score .is-playing').length })",
                    measure_id,
                )
                check(
                    f"{label}: bar box {measure_id} lights up without note lighting",
                    lit["bars"] == 1 and lit["target"] and lit["notes"] == 0,
                    lit,
                )

            # Movement II: repeats forced on despite MIDI repeats off -> pass 1 and pass 2 bar-box tracking
            page.click("#play")
            view.state("playing", 15000)
            seek_and_check("II", "ue1937-II-m005", "5", 1, 0.10, "recording II pass 1")
            seek_and_check("II", "ue1937-II-m005", "5", 2, 0.10, "recording II pass 2")
            check("recording II: pass 2 shown in position readout", "(pass 2)" in page.inner_text("#player-position"), page.inner_text("#player-position"))
            page.click("#stop")
            view.state("idle", 10000)

            # Movement I: rate-sensitive seek (bar 35 distinguishes rate=1.05 from rate=1.0), page turn, pause/resume, Stop
            view.open("I")
            view.wait(
                "recording I cues ready",
                "() => document.getElementById('player').dataset.state === 'idle' && document.getElementById('recording-status').textContent === 'Ready to play.'",
            )
            page1_label = page.inner_text("#page-label")
            page.click("#play")
            view.state("playing", 15000)
            seek_and_check("I", "ue1937-I-m020", "20", 1, 0.15, "recording I page 2")
            page2_label = page.inner_text("#page-label")
            check("recording I: page turn follows bar 20", page2_label != page1_label, f"{page1_label} -> {page2_label}")
            seek_and_check("I", "ue1937-I-m035", "35", 1, 0.15, "recording I rate-sensitive bar 35")

            page.evaluate("document.activeElement?.blur()")
            page.keyboard.press("Space")
            view.state("paused", 10000)
            paused1 = page.evaluate("() => { const a = document.getElementById('recording-audio'); return { paused: a.paused, t: a.currentTime }; }")
            page.wait_for_timeout(300)
            paused2 = page.evaluate("() => { const a = document.getElementById('recording-audio'); return { paused: a.paused, t: a.currentTime }; }")
            lit_paused = page.evaluate(
                "() => Boolean(document.querySelector('#score g.measure#ue1937-I-m035 > rect.measure-box.is-playing-bar'))"
            )
            check(
                "recording I: pause freezes media clock and keeps bar box lit",
                paused1["paused"] and paused2["paused"] and abs(paused2["t"] - paused1["t"]) < 0.01 and lit_paused,
                f"paused={paused1['paused']}/{paused2['paused']} t={paused1['t']:.3f}->{paused2['t']:.3f} lit={lit_paused}",
            )
            page.keyboard.press("Space")
            view.state("playing", 10000)
            resumed_start = page.evaluate("() => { const a = document.getElementById('recording-audio'); return { paused: a.paused, t: a.currentTime }; }")
            page.wait_for_timeout(300)
            resumed_after = page.evaluate("() => { const a = document.getElementById('recording-audio'); return { paused: a.paused, t: a.currentTime }; }")
            check(
                "recording I: resume continues from paused media time without seeking",
                not resumed_start["paused"]
                and not resumed_after["paused"]
                and abs(resumed_start["t"] - paused2["t"]) < 0.25
                and paused2["t"] + 0.10 < resumed_after["t"] < paused2["t"] + 2.0,
                f"paused={paused2['t']:.3f}, start={resumed_start['t']:.3f}, after={resumed_after['t']:.3f}",
            )

            page.click("#stop")
            view.state("idle", 10000)
            check(
                "recording I: Stop clears bar box and returns to start page",
                page.locator("#score rect.measure-box.is-playing-bar").count() == 0
                and page.inner_text("#page-label") == page1_label,
                page.inner_text("#page-label"),
            )

            # Movement III: starting playback directly from the media element enables page following
            view.open("III")
            view.wait(
                "recording III cues ready",
                "() => document.getElementById('player').dataset.state === 'idle' && document.getElementById('recording-status').textContent === 'Ready to play.'",
            )
            m3_page1 = page.inner_text("#page-label")
            page.evaluate("() => document.getElementById('recording-audio').play()")
            view.state("playing", 15000)
            check("recording III: native media play enables page following", view.data("follow") == "true", view.data("follow"))
            seek_and_check("III", "ue1937-III-m042", "42", 1, 0.15, "recording III bar 42")
            m3_page3 = page.inner_text("#page-label")
            check("recording III: native media play turns page to bar 42", m3_page3 != m3_page1, f"{m3_page1} -> {m3_page3}")
            page.click("#prev")
            check("recording III: manual page turn disables following during playback", view.data("follow") == "false", view.data("follow"))
            page.click("#stop")
            view.state("idle", 10000)

            forbidden = [u for u in requests if re.search(r"player\.js|tone|smplr|soundfont", u, re.I) or YOUTUBE_HOST_RE.search(u)]
            check("recording mode: zero MIDI library or YouTube requests", not forbidden, forbidden[:2] or "")
            midi_renders = page.evaluate("() => window.__midiRenders")
            check(
                "recording mode: zero AudioContext or Verovio renderToMIDI calls",
                page.evaluate("() => window.__audioContexts") == 0 and midi_renders == 0 and view.data("midiRenders") == "0",
                f"audioContexts={page.evaluate('() => window.__audioContexts')}, renderToMIDI={midi_renders}, dataset={view.data('midiRenders')}",
            )
            check("recording mode: no console or page errors", not errors, errors[:3] or "")
        finally:
            context.close()
            server.shutdown()


def run(site: Path, browser_name: str, screenshot: str | None) -> Checks:
    check = Checks()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(RangeQuiet, directory=str(site)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with sync_playwright() as p:
        browser = getattr(p, browser_name).launch()
        page = browser.new_page(viewport={"width": 1400, "height": 900})
        page.add_init_script(AUDIO_TAP)
        errors: list[str] = []
        requests: list[str] = []
        page.on("console", lambda m: errors.append(m.text[:200]) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)[:200]))
        page.on("request", lambda r: requests.append(r.url))
        page.goto(f"http://127.0.0.1:{server.server_address[1]}/#I")
        page.wait_for_selector("#score svg", timeout=60000)
        view = Viewer(page, check)

        check("Playback is off by default", not page.is_checked("#playback") and page.is_hidden("#player"))
        page.check("#playback")
        check("the switch shows the player and its note", page.is_visible("#play") and "not played" in page.inner_text("#player-note"))
        view.wait(
            "recording selector offers published Loriod 1961",
            "() => !document.getElementById('playback-source').hidden && [...document.querySelectorAll('#playback-source option')].some(o => o.value === 'loriod-1961')",
        )
        early = [u for u in requests if re.search(r"player\.js|tone|smplr|soundfont", u, re.I)]
        check("nothing for playback loads before Play", not early, early[:2] or "")
        early_rec = [u for u in requests if re.search(r"recording-sync\.js|loriod-1961\.json", u, re.I) or YOUTUBE_HOST_RE.search(u)]
        check("nothing for recording loads before selecting a recording", not early_rec, early_rec[:2] or "")

        for movement in MOVEMENTS:
            check_movement(view, check, movement)
        check_repeats(view, check)
        check_turn_and_controls(view, check, screenshot)
        check_youtube_consent(view, check, requests)
        check("no console or page errors", not errors, errors[:3] or "")

        check_recording_playback(browser, site, check)
        browser.close()
    server.shutdown()
    return check


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--site", type=Path, help="a finished build; default: build into a temporary folder")
    parser.add_argument("--browser", choices=("chromium", "firefox"), default="chromium")
    parser.add_argument("--screenshot", help="save the page while the music plays over the scan")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        site = args.site
        if site is None:
            site = Path(folder) / "site"
            subprocess.run([sys.executable, str(ROOT / "scripts/build_site.py"), str(site)], check=True, stdout=subprocess.DEVNULL)
        check = run(site.resolve(), args.browser, args.screenshot)
    print(f"{check.count - len(check.failed)}/{check.count} passed" + (f"; failed: {'; '.join(check.failed)}" if check.failed else ""))
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
