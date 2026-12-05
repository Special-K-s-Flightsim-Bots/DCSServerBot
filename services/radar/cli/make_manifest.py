#!/usr/bin/env python3
"""Derive a theatre manifest from a terrain's ``beacons.lua``.

The manifest describes the square a theatre's tiles cover, in DCS metres: ``origin`` is its
north-west corner, ``extent`` its side. DCS stores neither — the airfields do give the area
away, and every terrain ships them in plain text, so this script takes the outermost
airfields, adds a leeway, and snaps the result to the power-of-two square and tile grid the
reader requires. The rules live in :mod:`services.radar.manifest`; this file is the command.

    python services/radar/cli/make_manifest.py --terrain Kola --beacons <path to beacons.lua>
    python services/radar/cli/make_manifest.py --terrain Kola --beacons <...> --leeway 80000 --write

Without ``--write`` the manifest is printed, so the bounds can be checked before they become
a file. ``--write`` stores ``<out>/<terrain>/manifest.json`` — beside the tiles it describes, in
the tile root, never in the package — validated by the reader's own rules, so a manifest this
script produces is one the page can load.

The projection is NOT derived here: its constants live in
:mod:`services.radar.projection`, one line per theatre, and the script refuses a theatre that
table does not know.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from services.radar.grid import write_manifest
from services.radar.manifest import named_places  # noqa: E402
from services.radar.beacons import parse_beacons  # noqa: E402
from services.radar.manifest import (  # noqa: E402,F401 - re-exported for callers
    DEFAULT_LEEWAY,
    DEFAULT_LEVELS,
    TILE_PX,
    build_manifest as make_manifest,
    canonical_name,
    grid_from_airbases,
    square_side,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="derive a theatre manifest from beacons.lua")
    parser.add_argument("--terrain", required=True, help="theatre name, e.g. Kola")
    parser.add_argument("--beacons", type=Path, required=True,
                        help="path to the terrain's beacons.lua")
    parser.add_argument("--leeway", type=float, default=DEFAULT_LEEWAY,
                        help=f"metres of margin around the outermost airfield "
                             f"(default {DEFAULT_LEEWAY:g})")
    parser.add_argument("--levels", type=int, nargs="*", default=None,
                        help="zoom levels to bake (default 0 1 2 3 4 5 6)")
    parser.add_argument("--out", type=Path, default=REPO / "radar",
                        help="tile root the manifest belongs to (default <repo>/radar); the file "
                             "lands in <out>/<terrain>/manifest.json, beside its tiles")
    parser.add_argument("--cache", type=Path, default=None,
                        help="the bake's cache directory; when it holds the Natural Earth download, "
                             "the place names are refreshed into the manifest too, with no re-cut "
                             "of any tile")
    parser.add_argument("--write", action="store_true",
                        help="write <out>/<terrain>/manifest.json instead of printing it")
    args = parser.parse_args(argv)

    airbases = parse_beacons(args.beacons)
    if not airbases:
        print(f"{args.beacons}: no airfield beacons found", file=sys.stderr)
        return 2
    print(f"{args.terrain}: {len(airbases)} airfields, leeway {args.leeway:g} m")
    try:
        manifest = make_manifest(args.terrain, airbases, leeway=args.leeway, levels=args.levels)
    except KeyError as exc:
        print(f"{exc}\nAdd the projection to services/radar/projection.py first.", file=sys.stderr)
        return 3

    # the page draws the airfields from the manifest, so a manifest written here carries them too:
    # refreshing them must not need a re-cut of every tile
    if args.cache and (Path(args.cache) / "ne").is_dir():
        try:
            import build_tiles as _bake

            from services.radar.projection import tmerc_forward

            places = _bake.fetch_ne_layer("town", "town", manifest["bounds"], Path(args.cache),
                                          projection=manifest["projection"])
            collected = []
            for element in places["elements"]:
                name = str(element.get("tags", {}).get("name") or "").strip()
                if not name:
                    continue
                x, z = tmerc_forward(element["lat"], element["lon"], manifest["projection"])
                collected.append({"name": name, "x": x, "z": z,
                                  "city": element.get("tags", {}).get("place") == "city"})
            manifest["towns"] = named_places(collected)
            print(f"places: {len(manifest['towns'])} named, from the cache")
        except Exception as exc:  # noqa: BLE001 - the manifest is still worth writing
            print(f"places skipped: {exc}", file=sys.stderr)
    manifest["airbases"] = [{"name": str(a["name"]), "x": round(float(a["x"]), 1),
                             "z": round(float(a["z"]), 1)} for a in airbases]
    text = json.dumps(manifest, indent=2) + "\n"
    if not args.write:
        print(text)
        return 0
    path = write_manifest(args.out, manifest)
    print(f"manifest written: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
