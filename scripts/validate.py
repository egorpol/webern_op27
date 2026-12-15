#!/usr/bin/env python3
"""Run the edition's validation gate: CAMAT's MEI validator and recording anchor checks.

This is a thin wrapper around camat.mei_validation (camat-validate-mei) with
the repository's settings: the bundled CMN 5.1 schema, the required checks
(XML references, RELAX NG, embedded Schematron, image resources, input
hashes), Verovio rendering, the CAMAT parse, and recording timing-data checks
(every anchor in site/recordings/index.json resolves to a repeat-expanded
Verovio measureOn id with strictly increasing times and score positions). The
MEI validation run goes to validation/runs/<UTC timestamp>/ (run.json,
findings.json, findings.csv).

The run passes only if every required check, both consumer checks, and the
recording timing-data checks pass.
Schematron needs saxonche (CAMAT's `validation` extra); without it the script
stops before running, since a run that skips Schematron is not a pass.

CAMAT is imported from the installed package or, failing that, from the
checkout given by --camat or $CAMAT_DIR (default: ../../camat_v2 next to
this repository).

Usage: python scripts/validate.py [mei/webern-op27-*.mei ...]
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCHEMA = REPO / "schemas" / "mei-CMN-5.1.rng"
RUNS = REPO / "validation" / "runs"
DEFAULT_FILES = [REPO / "mei" / f"webern-op27-{mvt}.mei" for mvt in ("I", "II", "III")]
DEFAULT_RECORDINGS_INDEX = REPO / "site" / "recordings" / "index.json"
VALID_ANCHOR_METHODS = {"dtw", "tapped", "corrected"}
MEI_NS = "{http://www.music-encoding.org/ns/mei}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
MOVEMENT_FILE_RE = re.compile(r"^webern-op27-([A-Za-z0-9]+)\.mei$")


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"invalid JSON constant: {token}")


def _load_json_strict(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _display_path(path: Path) -> str:
    resolved = path.resolve()
    return str(resolved.relative_to(REPO)) if resolved.is_relative_to(REPO) else str(resolved)


def _infer_movement_files(files: list[Path]) -> dict[str, Path]:
    selected: dict[str, Path] = {}
    for path in files:
        match = MOVEMENT_FILE_RE.match(path.name)
        if not match:
            continue
        mvt = match.group(1)
        if mvt in selected:
            raise SystemExit(f"multiple MEI inputs supplied for movement {mvt}: {selected[mvt]} and {path}")
        selected[mvt] = path.resolve()
    return selected


def _measure_info(mei_path: Path) -> tuple[set[str], dict[str, float]]:
    import verovio

    try:
        root = ET.parse(mei_path).getroot()
    except (OSError, ET.ParseError) as exc:
        raise ValueError(f"could not parse MEI XML {mei_path}: {exc}") from exc
    notated_ids = {
        mid
        for measure in root.iter(f"{MEI_NS}measure")
        if (mid := measure.get(XML_ID))
    }
    if not notated_ids:
        raise ValueError(f"{mei_path} contains no <measure xml:id=...>")

    verovio.enableLog(False)
    toolkit = verovio.toolkit()
    toolkit.setOptions({"expandNever": False})
    if not toolkit.loadFile(str(mei_path)):
        raise ValueError(f"Verovio could not load {mei_path}")
    timemap = toolkit.renderToTimemap({"includeMeasures": True})
    if not timemap or not _is_finite_number(timemap[-1].get("qstamp")):
        raise ValueError(f"Verovio timemap for {mei_path} has no finite end qstamp")
    positions: dict[str, float] = {}
    for event in timemap:
        measure_on = event.get("measureOn")
        qstamp = event.get("qstamp")
        if isinstance(measure_on, str) and _is_finite_number(qstamp):
            positions[measure_on] = float(qstamp)
    if not positions:
        raise ValueError(f"Verovio timemap for {mei_path} contains no measureOn events")
    return notated_ids, positions


def validate_recordings(
    index_path: Path = DEFAULT_RECORDINGS_INDEX,
    mei_dir: Path | None = None,
    mei_by_movement: dict[str, Path] | None = None,
) -> tuple[list[str], dict[str, object]]:
    """Validate recording catalog entries, sources, and anchor resolution against MEI & Verovio."""
    mei_root = mei_dir or (REPO / "mei")
    errors: list[str] = []
    input_hashes: dict[str, str] = {}
    checked_movements: set[str] = set()
    stats: dict[str, object] = {
        "recordings": 0,
        "movements": 0,
        "anchors": 0,
        "measures": 0,
        "checked_movements": [],
        "input_hashes": input_hashes,
    }
    if not index_path.is_file():
        return [f"recording catalog not found: {index_path}"], stats
    input_hashes[_display_path(index_path)] = _sha256_file(index_path)
    try:
        catalog = _load_json_strict(index_path)
    except (OSError, ValueError) as exc:
        return [f"{index_path}: invalid JSON ({exc})"], stats
    if not isinstance(catalog, dict) or not isinstance(catalog.get("recordings"), list):
        return [f"{index_path}: expected object with a 'recordings' list"], stats

    recordings_dir = index_path.parent.resolve()
    site_dir = recordings_dir.parent
    seen_ids: set[str] = {"midi"}
    seen_targets: set[Path] = set()
    seen_paths: set[Path] = set()
    measure_cache: dict[Path, tuple[set[str], dict[str, float]]] = {}

    for idx, entry in enumerate(catalog["recordings"]):
        label_ctx = f"{index_path} recordings[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{label_ctx}: expected object")
            continue
        rec_id = entry.get("id")
        rec_label = entry.get("label")
        rec_file = entry.get("file")
        if not isinstance(rec_id, str) or not rec_id.strip():
            errors.append(f"{label_ctx}: missing non-empty string 'id'")
            continue
        if rec_id in seen_ids:
            errors.append(f"{label_ctx}: duplicate or reserved recording id {rec_id!r}")
            continue
        seen_ids.add(rec_id)
        if not isinstance(rec_label, str) or not rec_label.strip():
            errors.append(f"{label_ctx} ({rec_id}): missing non-empty string 'label'")
        if not isinstance(rec_file, str) or not rec_file.strip():
            errors.append(f"{label_ctx} ({rec_id}): missing non-empty string 'file'")
            continue
        target = Path(rec_file)
        if target.is_absolute() or target.parts[:1] != ("recordings",) or ".." in target.parts or target.suffix != ".json":
            errors.append(f"{label_ctx} ({rec_id}): invalid catalog file path {rec_file!r}")
            continue
        rec_path = (site_dir / target).resolve()
        if not rec_path.is_relative_to(recordings_dir):
            errors.append(f"{label_ctx} ({rec_id}): catalog file escapes recordings dir: {rec_file!r}")
            continue
        if target in seen_targets or rec_path in seen_paths:
            errors.append(f"{label_ctx} ({rec_id}): duplicate catalog output file {rec_file!r}")
            continue
        seen_targets.add(target)
        seen_paths.add(rec_path)
        if not rec_path.is_file():
            errors.append(f"{label_ctx} ({rec_id}): recording file not found: {rec_file}")
            continue

        stats["recordings"] = int(stats["recordings"]) + 1
        input_hashes[_display_path(rec_path)] = _sha256_file(rec_path)
        try:
            data = _load_json_strict(rec_path)
        except (OSError, ValueError) as exc:
            errors.append(f"{rec_file}: invalid JSON ({exc})")
            continue
        if not isinstance(data, dict):
            errors.append(f"{rec_file}: expected top-level JSON object")
            continue

        meta = data.get("recording")
        if not isinstance(meta, dict) or not any(
            meta.get(k) not in (None, "") for k in ("performer", "year", "label")
        ):
            errors.append(f"{rec_file}: 'recording' metadata must include performer, year, or label")

        ref_movements: dict[str, object] | None = None
        ref = data.get("reference")
        if ref is not None:
            if not isinstance(ref, dict):
                errors.append(f"{rec_file}: 'reference' must be an object")
            elif "movements" in ref:
                if not isinstance(ref["movements"], dict):
                    errors.append(f"{rec_file}: 'reference.movements' must be an object")
                else:
                    ref_movements = ref["movements"]
                    for mvt, bounds in ref_movements.items():
                        if (
                            not isinstance(bounds, list)
                            or len(bounds) != 2
                            or not all(_is_finite_number(v) for v in bounds)
                            or float(bounds[0]) < 0
                            or float(bounds[1]) <= float(bounds[0])
                        ):
                            errors.append(f"{rec_file}: invalid reference.movements[{mvt!r}] bounds {bounds!r}")

        movements = data.get("movements")
        if not isinstance(movements, dict) or not movements:
            errors.append(f"{rec_file}: 'movements' must be a non-empty object")
            continue

        for mvt, mvt_data in movements.items():
            mvt_ctx = f"{rec_file} movement {mvt}"
            default_mei = mei_root / f"webern-op27-{mvt}.mei"
            if mei_by_movement is not None:
                if mvt not in mei_by_movement:
                    if not default_mei.is_file():
                        errors.append(f"{mvt_ctx}: no MEI file {default_mei.name}")
                    continue
                mei_path = mei_by_movement[mvt]
            else:
                mei_path = default_mei
            if not mei_path.is_file():
                errors.append(f"{mvt_ctx}: no MEI file {mei_path.name}")
                continue
            checked_movements.add(mvt)
            input_hashes[_display_path(mei_path)] = _sha256_file(mei_path)
            if ref_movements is not None and mvt not in ref_movements:
                errors.append(f"{mvt_ctx}: missing from reference.movements")
            if not isinstance(mvt_data, dict):
                errors.append(f"{mvt_ctx}: expected object")
                continue

            sources = mvt_data.get("sources")
            if not isinstance(sources, list) or not sources:
                errors.append(f"{mvt_ctx}: 'sources' must be a non-empty list")
            else:
                for s_idx, src in enumerate(sources):
                    s_ctx = f"{mvt_ctx} sources[{s_idx}]"
                    if not isinstance(src, dict):
                        errors.append(f"{s_ctx}: expected object")
                        continue
                    s_type = src.get("type")
                    if s_type == "youtube":
                        if not isinstance(src.get("id"), str) or not src["id"].strip():
                            errors.append(f"{s_ctx}: youtube source requires non-empty string 'id'")
                    elif s_type == "audio":
                        audio_ref = src.get("url") or src.get("file")
                        if not isinstance(audio_ref, str) or not audio_ref.strip():
                            errors.append(f"{s_ctx}: audio source requires non-empty 'url' or 'file'")
                        elif "://" not in audio_ref and ".." in Path(audio_ref).parts:
                            errors.append(f"{s_ctx}: audio path must not traverse parents: {audio_ref!r}")
                    else:
                        errors.append(f"{s_ctx}: unsupported source type {s_type!r}")
                    if not _is_finite_number(src.get("offset")):
                        errors.append(f"{s_ctx}: 'offset' must be a finite number")
                    rate = src.get("rate")
                    if not _is_finite_number(rate) or float(rate) <= 0:
                        errors.append(f"{s_ctx}: 'rate' must be a finite positive number")

            anchors = mvt_data.get("anchors")
            if not isinstance(anchors, list) or not anchors:
                errors.append(f"{mvt_ctx}: 'anchors' must be a non-empty list")
                continue

            if mei_path not in measure_cache:
                try:
                    measure_cache[mei_path] = _measure_info(mei_path)
                except ValueError as exc:
                    errors.append(f"{mvt_ctx}: {exc}")
                    continue
            notated_ids, positions = measure_cache[mei_path]
            stats["movements"] = int(stats["movements"]) + 1
            stats["measures"] = int(stats["measures"]) + len(positions)

            seen_anchors: set[tuple[str, int]] = set()
            resolved_raw_ids: set[str] = set()
            last_t = -math.inf
            last_q = -math.inf
            for a_idx, anchor in enumerate(anchors):
                a_ctx = f"{mvt_ctx} anchors[{a_idx}]"
                if not isinstance(anchor, dict):
                    errors.append(f"{a_ctx}: expected object")
                    continue
                measure = anchor.get("measure")
                pass_num = anchor.get("pass")
                t = anchor.get("t")
                how = anchor.get("how")
                if not isinstance(measure, str) or not measure.strip():
                    errors.append(f"{a_ctx}: missing non-empty string 'measure'")
                    continue
                if measure not in notated_ids:
                    errors.append(f"{a_ctx}: {measure} is not a notated MEI <measure xml:id>")
                    continue
                if not isinstance(pass_num, int) or isinstance(pass_num, bool) or pass_num < 1:
                    errors.append(f"{a_ctx} ({measure}): 'pass' must be an integer >= 1")
                    continue
                if not _is_finite_number(t):
                    errors.append(f"{a_ctx} ({measure}): 't' must be a finite number")
                    continue
                if how is not None and (not isinstance(how, str) or how not in VALID_ANCHOR_METHODS):
                    errors.append(f"{a_ctx} ({measure}): invalid 'how' value {how!r}")
                raw_id = measure if pass_num == 1 else f"{measure}-rend{pass_num}"
                key = (measure, pass_num)
                if key in seen_anchors:
                    errors.append(f"{a_ctx}: duplicate anchor for {raw_id}")
                    continue
                seen_anchors.add(key)
                if raw_id not in positions:
                    errors.append(f"{a_ctx}: {raw_id} does not match any Verovio measureOn id")
                    continue
                resolved_raw_ids.add(raw_id)
                t_val = float(t)
                q_val = positions[raw_id]
                if t_val <= last_t:
                    errors.append(f"{a_ctx} ({raw_id}): reference time {t_val} is not > previous {last_t}")
                if q_val <= last_q:
                    errors.append(f"{a_ctx} ({raw_id}): score position {q_val} is not > previous {last_q}")
                last_t = max(last_t, t_val)
                last_q = max(last_q, q_val)
                stats["anchors"] = int(stats["anchors"]) + 1

            missing = [mid for mid in positions if mid not in resolved_raw_ids]
            if missing:
                preview = ", ".join(missing[:5]) + (f" (+{len(missing) - 5} more)" if len(missing) > 5 else "")
                errors.append(f"{mvt_ctx}: missing {len(missing)} played measureOn anchor(s): {preview}")

    stats["checked_movements"] = sorted(checked_movements)
    return errors, stats


def import_camat(checkout: Path):
    if importlib.util.find_spec("camat") is None:
        if not (checkout / "camat" / "mei_validation.py").is_file():
            raise SystemExit(f"CAMAT not installed and no checkout at {checkout}; pass --camat")
        sys.path.insert(0, str(checkout))
    from camat.mei_validation import run_mei_validation

    return run_mei_validation


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("files", nargs="*", type=Path, default=DEFAULT_FILES)
    parser.add_argument("--camat", type=Path,
                        default=Path(os.environ.get("CAMAT_DIR", REPO.parents[1] / "camat_v2")))
    parser.add_argument("--output-dir", type=Path,
                        help="run directory (default: validation/runs/<UTC timestamp>)")
    parser.add_argument("--recordings-index", type=Path, default=DEFAULT_RECORDINGS_INDEX,
                        help="recording catalog JSON to validate (default: site/recordings/index.json)")
    args = parser.parse_args(argv)

    if importlib.util.find_spec("saxonche") is None:
        raise SystemExit("saxonche is missing, so Schematron would be skipped; "
                         "install CAMAT's `validation` extra (or saxonche) first")
    run_mei_validation = import_camat(args.camat.resolve())
    output_dir = args.output_dir or RUNS / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    mei_by_movement = _infer_movement_files(args.files)

    result = run_mei_validation(args.files, root=REPO, output_dir=output_dir, schema=SCHEMA,
                                check_verovio=True, check_camat_parse=True)
    record = result.record
    for name, entry in record["executions"].items():
        if entry.get("requested"):
            print(f"  {name:20} {entry['status']}")
    recording_errors, rec_stats = validate_recordings(
        args.recordings_index, mei_by_movement=mei_by_movement,
    )
    recordings_report = output_dir / "recordings.json"
    recordings_report.write_text(
        json.dumps(
            {
                "status": "failed" if recording_errors else "passed",
                "index": _display_path(args.recordings_index),
                "checked_movements": rec_stats["checked_movements"],
                "stats": {
                    k: rec_stats[k] for k in ("recordings", "movements", "anchors", "measures")
                },
                "input_hashes": rec_stats["input_hashes"],
                "errors": recording_errors,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    if recording_errors:
        print(f"  {'recordings':20} failed ({len(recording_errors)} error(s))")
        for err in recording_errors:
            print(f"    ! {err}")
    else:
        print(
            f"  {'recordings':20} passed "
            f"({rec_stats['recordings']} recording(s), {rec_stats['anchors']}/{rec_stats['measures']} anchors)"
        )
    by_file = collections.Counter((Path(f.get("file") or "-").name, f.get("severity")) for f in result.findings)
    for (name, severity), count in sorted(by_file.items(), key=str):
        print(f"  {name}: {count} {severity}")
    print(f"findings: {len(result.findings)}; conformance: {record['conformance']}; "
          f"required checks: {record['required_checks_status']}; consumers: {record['consumer_diagnostics']}; "
          f"recordings: {'failed' if recording_errors else 'passed'}")
    print(f"run: {output_dir.relative_to(REPO) if output_dir.is_relative_to(REPO) else output_dir}")
    return 0 if result.passed and record["consumer_diagnostics"] == "passed" and not recording_errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
