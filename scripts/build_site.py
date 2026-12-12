#!/usr/bin/env python3
"""Assemble the static viewer for GitHub Pages.

Copies site/ (the viewer), the three MEI files and
facsimiles/ue1937/pages.json into OUT, in the layout the viewer fetches
them from. The default build includes only recordings listed in the committed
catalog. Draft recordings, local audio and the calibration panel require
explicit flags. OUT is emptied first.

Standard library only.

Usage: python scripts/build_site.py [OUT]    (default: _site)
Preview: python -m http.server -d _site, then open http://localhost:8000/
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = [
    ("site/index.html", "index.html"),
    ("site/viewer.css", "viewer.css"),
    ("site/viewer.js", "viewer.js"),
    ("site/player.js", "player.js"),
    ("site/recording-sync.js", "recording-sync.js"),
    ("site/recordings/index.json", "recordings/index.json"),
    ("facsimiles/ue1937/pages.json", "facsimiles/ue1937/pages.json"),
] + [(f"mei/webern-op27-{mvt}.mei", f"mei/webern-op27-{mvt}.mei") for mvt in ("I", "II", "III")]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", metavar="OUT", nargs="?", type=Path, default=ROOT / "_site")
    parser.add_argument("--recording", metavar="PATH", type=Path, action="append", default=[])
    parser.add_argument("--audio", metavar="PATH", type=Path, action="append", default=[])
    parser.add_argument("--calibrate", action="store_true")
    args = parser.parse_args()
    out = args.out.resolve()
    if out == ROOT or ROOT.is_relative_to(out):
        print(f"refusing to empty {out}", file=sys.stderr)
        return 1
    catalog = json.loads((ROOT / "site/recordings/index.json").read_text(encoding="utf-8"))
    entries = catalog["recordings"]
    copies = [(ROOT / source, Path(target)) for source, target in FILES]
    targets = {target for _, target in copies}
    ids = {"midi", *(entry["id"] for entry in entries)}

    def add(source: Path, target: Path) -> None:
        if target in targets:
            parser.error(f"duplicate output file: {target}")
        targets.add(target)
        copies.append((source, target))

    for entry in entries:
        target = Path(entry["file"])
        if target.parts[:1] != ("recordings",) or ".." in target.parts or target.suffix != ".json":
            parser.error(f"invalid recording catalog path: {target}")
        source = ROOT / "site" / target
        if not source.resolve().is_relative_to(ROOT / "site/recordings"):
            parser.error(f"recording catalog path points outside site/recordings: {target}")
        add(source, target)
    for source in args.recording:
        if source.suffix.lower() != ".json" or source.stem in ids:
            parser.error(f"expected a recording JSON with a unique ID: {source}")
        try:
            metadata = json.loads(source.read_text(encoding="utf-8"))["recording"]
            label = " ".join(str(metadata[k]) for k in ("performer", "year") if metadata.get(k))
            label = label or metadata.get("label") or source.stem
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            parser.error(f"invalid recording {source}: {error}")
        target = Path("recordings") / source.name
        add(source, target)
        entries.append({"id": source.stem, "label": label, "file": target.as_posix()})
        ids.add(source.stem)
    for source in args.audio:
        add(source, Path("recordings") / source.name)
    if args.calibrate:
        add(ROOT / "tools/calibrate.js", Path("calibrate.js"))

    for source, _ in copies:
        if not source.is_file() or source.resolve().is_relative_to(out):
            parser.error(f"input file must exist outside OUT: {source}")
    if out.exists():
        shutil.rmtree(out)
    for source, target in copies:
        destination = out / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        print(f"{source.relative_to(ROOT) if source.is_relative_to(ROOT) else source} -> {target}")
    if args.recording:
        (out / "recordings/index.json").write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
