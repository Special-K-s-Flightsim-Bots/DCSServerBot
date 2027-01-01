#!/usr/bin/env python3
"""DCS coverage sweep for the anticheat allowed-weapons matrix.

Usage:
    python sweep_allowlist.py --dcs-path "/path/to/DCS World Server" \
        [--stations dcs_aircraft_stations.json] [--runtime dcs_clsid_weapons.json]

Runs the generator, then compares every declared (aircraft, CLSID) reference from all its
sources (module station tables, module and stock MissionEditor presets, MissionGenerator
``pylons`` and the runtime station table when given) against the generated matrix. A reference
that resolves to a weapon typeName but is missing from the matrix is a coverage gap and exits
non-zero; a reference whose CLSID resolves to no weapon typeName is listed as unknown.

Nothing is written: this is a read-only check over an installation.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from plugins.anticheat.allowlist import (  # noqa: E402
    _normalize_runtime_map, _normalize_station_map, build_allowlist,
)


def _load_fragment(path: str | None, fingerprint_key: bool) -> dict:
    if not path:
        return {}
    with open(path, encoding="utf-8") as handle:
        raw = json.load(handle)
    if not isinstance(raw, dict):
        return {}
    if fingerprint_key:
        # a per-fingerprint cache file: concatenate every fingerprint's map
        merged: dict = {}
        for value in raw.values():
            if isinstance(value, dict):
                if fingerprint_key == "stations":
                    for aircraft, clsids in _normalize_station_map(value).items():
                        merged.setdefault(aircraft, [])
                        merged[aircraft] = sorted(set(merged[aircraft]) | set(clsids))
                else:
                    merged.update(_normalize_runtime_map(value))
        return merged
    return _normalize_runtime_map(raw)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dcs-path", required=True,
                        help="DCS World installation directory (contains CoreMods/ and Scripts/)")
    parser.add_argument("--stations",
                        help="runtime station cache (dcs_aircraft_stations.json)")
    parser.add_argument("--runtime",
                        help="runtime CLSID map cache (dcs_clsid_weapons.json)")
    args = parser.parse_args(argv)

    dcs_path = Path(args.dcs_path)
    if not (dcs_path / "CoreMods" / "aircraft").is_dir():
        print(f"error: {dcs_path} does not contain CoreMods/aircraft", file=sys.stderr)
        return 2
    station_map = _load_fragment(args.stations, "stations")
    runtime_map = _load_fragment(args.runtime, "runtime")
    allowlist, report = build_allowlist(str(dcs_path), station_map=station_map,
                                        runtime_map=runtime_map or None)
    coverage = report.get("coverage", {})
    print(f"aircraft: {report['aircraft']}")
    print(f"weapons resolved: {report['weapons_total']}")
    print(f"declared references: {coverage.get('declared_references', 0)} "
          f"(resolved {coverage.get('resolved_references', 0)})")
    print(f"skipped declared references (dropped aircraft): "
          f"{coverage.get('dropped_aircraft_references', 0)}")
    gaps = coverage.get("gap_examples", [])
    print(f"coverage gaps: {coverage.get('gap_count', 0)}")
    for gap in gaps:
        print(f"  gap: {gap['aircraft']} lacks {gap['weapon']} "
              f"({gap['clsid']} from {gap['source']}): {gap.get('reason', '')}")
    unknown = coverage.get("unknown_examples", [])
    print(f"unknown declared references: {coverage.get('unknown_count', 0)}")
    for item in unknown:
        print(f"  unknown: {item['aircraft']} {item['clsid']} "
              f"(from {item['source']})")
    return 1 if coverage.get("gap_count", 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
