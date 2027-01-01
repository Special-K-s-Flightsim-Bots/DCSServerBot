#!/usr/bin/env python3
"""Build the anticheat allowed-weapons table from a DCS World installation.

Usage:
    python build_allowlist.py --dcs-path "/path/to/DCS World Server" \
        [--mods-root "/path/to/Saved Games/<instance>/Mods/aircraft"] \
        [--output plugins/anticheat/allowed_weapons.json]

The generator lives in ``plugins/anticheat/allowlist.py`` (the plugin uses the same function
for its per-instance cache). Extra roots are scanned after the DCS install's
``CoreMods/aircraft`` and ``Mods/aircraft``; a later root replaces an earlier root's entry for
the same aircraft typeName. Each aircraft's allowed set is the union of its station-table
CLSIDs and its ``UnitPayloads/<Type>.lua`` preset CLSIDs. An aircraft whose resolved set is
empty is always dropped. A result with 0 aircraft is an error and the output is not written.
The output is a flat JSON object mapping aircraft typeName to the sorted list of allowed
weapon typeNames.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from plugins.anticheat.allowlist import FC_TYPES, build_allowlist  # noqa: E402

DEFAULT_OUTPUT = Path(__file__).resolve().parent.parent / "allowed_weapons.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the anticheat allowed-weapons table.")
    parser.add_argument("--dcs-path", required=True,
                        help="DCS World installation directory (contains CoreMods/ and Scripts/)")
    parser.add_argument("--mods-root", action="append", default=[],
                        help="extra aircraft module root (e.g. Saved Games/<instance>/Mods/aircraft)")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT),
                        help="output JSON path (default: plugins/anticheat/allowed_weapons.json)")
    args = parser.parse_args(argv)

    dcs_path = Path(args.dcs_path)
    if not (dcs_path / "CoreMods" / "aircraft").is_dir():
        print(f"error: {dcs_path} does not contain CoreMods/aircraft", file=sys.stderr)
        return 2
    allowlist, report = build_allowlist(str(dcs_path), extra_roots=args.mods_root)
    output = Path(args.output)
    print(f"aircraft: {report['aircraft']}")
    print(f"weapons resolved: {report['weapons_total']}")
    print(f"declared loadouts: {report['loadouts']}")
    print(f"unresolved station/preset references: {report['unresolved_clsids']}")
    for name in sorted(report.get("unresolved_per_aircraft", {})):
        print(f"  unresolved {name}: {report['unresolved_per_aircraft'][name]}")
    unresolved_clsids = report.get("unresolved_clsids_by_aircraft", {})
    for name in FC_TYPES:
        clsids = unresolved_clsids.get(name, [])
        print(f"  FC unresolved {name}: {len(clsids)} {', '.join(clsids)}")
    print(f"dropped empty: {report.get('empty_dropped', 0)}")
    for name in report.get("empty_dropped_aircraft", []):
        print(f"  dropped empty: {name}")
    print(f"runtime station aircraft: {report.get('station_aircraft', 0)} "
          f"({report.get('station_clsids', 0)} CLSIDs)")
    coverage = report.get("coverage", {})
    print(f"coverage declared references: {coverage.get('declared_references', 0)} "
          f"(resolved {coverage.get('resolved_references', 0)})")
    print(f"coverage gaps: {coverage.get('gap_count', 0)}")
    for gap in coverage.get("gap_examples", []):
        print(f"  gap: {gap['aircraft']} lacks {gap['weapon']} "
              f"({gap['clsid']} from {gap['source']})")
    print(f"unknown declared references: {coverage.get('unknown_count', 0)}")
    for item in coverage.get("unknown_examples", []):
        print(f"  unknown: {item['aircraft']} {item['clsid']} (from {item['source']})")
    for name in sorted(report["per_aircraft"]):
        print(f"  {name}: {report['per_aircraft'][name]}")
    print(f"skipped modules: {len(report['skipped'])}")
    for item in report["skipped"]:
        print(f"  {item['file']}: {item['reason']}")
    if not allowlist:
        print("error: generation returned 0 aircraft; output not written", file=sys.stderr)
        return 1
    if report.get("mod_aircraft"):
        print(f"mod aircraft: {report['mod_aircraft']}")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(allowlist, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {output} ({output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
