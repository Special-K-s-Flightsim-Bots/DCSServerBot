#!/usr/bin/env python3
"""Package baked theatres so other installations can download them instead of baking.

A bake is mostly waiting on the public Overpass endpoints; the tiles themselves are a few tens of
megabytes. Publishing them once means every other community installs a theatre in seconds.

    python services/radar/cli/make_pack.py --root radar --out dist          # every baked theatre
    python services/radar/cli/make_pack.py --root radar --out dist --theatre Kola

Writes one ``radar-<theatre>-<hash>.zip`` per theatre (its tiles plus the ``manifest.json`` beside
them) and an index ``packs.json`` describing each pack::

    {"packs": {"Kola": {"file": "radar-kola-1f3c9a7b2d10.zip", "sha256": "...",
                        "bytes": 33120440, "evidence": "sha256:13f7fc0c...",
                        "theatre": "Kola"}}}

Upload the zips and the index side by side — the index is resolved relative to its own URL — and
point the service at it with ``packs_url``. A pack whose ``evidence`` is not the fingerprint an
installation computes from its own terrain is refused there, so a pack cut for an older version of a
map can never be drawn on a newer one.

The archive holds files at its root (``manifest.json``, ``0/…``, ``6/…``), which is exactly what an
extraction into ``<theatre_assets>/<theatre>/`` has to produce.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from services.radar.grid import MANIFEST_NAME, read_manifest  # noqa: E402


def log(message: str) -> None:
    print(message, flush=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pack_one(root: Path, theatre_dir: Path, out: Path, *, rebuild: bool = False) -> dict | None:
    """Zip one theatre's ready tiles; returns its index entry, or ``None`` when it is not baked."""
    theatre = theatre_dir.name
    manifest = read_manifest(root, theatre)
    if manifest is None:
        log(f"  {theatre}: no manifest - skipped (not baked)")
        return None
    evidence = str((manifest.get("evidence") or {}).get("sha256") or "")
    if not evidence:
        log(f"  {theatre}: manifest carries no evidence fingerprint - skipped")
        return None
    top = max(manifest["levels"])
    if not (theatre_dir / str(top) / "0" / "0.png").is_file():
        log(f"  {theatre}: level {top} is incomplete - skipped (not finished)")
        return None

    name = f"radar-{theatre}-{hashlib.sha1(evidence.encode()).hexdigest()[:12]}.zip"
    target = out / name
    if target.is_file() and not rebuild:
        log(f"  {theatre}: {name} already there")
    else:
        staging = out / (name + ".part")
        with zipfile.ZipFile(staging, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            zf.write(theatre_dir / MANIFEST_NAME, MANIFEST_NAME)
            for level in manifest["levels"]:
                base = theatre_dir / str(level)
                for path in sorted(base.rglob("*.png")):
                    zf.write(path, str(path.relative_to(theatre_dir)))
        staging.replace(target)
        log(f"  {theatre}: {name} ({target.stat().st_size / 1e6:.1f} MB)")
    return {
        "theatre": manifest["theatre"],
        "file": name,
        "sha256": _sha256(target),
        "bytes": target.stat().st_size,
        "evidence": evidence,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="package baked radar tiles for download")
    parser.add_argument("--root", type=Path, default=REPO / "radar",
                        help="tile root holding one directory per theatre (default <repo>/radar)")
    parser.add_argument("--out", type=Path, required=True, help="where the zips and index go")
    parser.add_argument("--theatre", action="append", default=None,
                        help="only this theatre (repeatable); default: every baked theatre")
    parser.add_argument("--index", type=Path, default=None,
                        help="index file to write or extend (default <out>/packs.json)")
    parser.add_argument("--rebuild", action="store_true", help="zip again even if the file exists")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    index_path = args.index or (out / "packs.json")

    existing: dict = {}
    if index_path.is_file():
        try:
            existing = json.loads(index_path.read_text(encoding="utf-8")).get("packs") or {}
        except ValueError:
            log(f"{index_path}: unreadable, starting a new index")

    wanted = {name.lower() for name in args.theatre} if args.theatre else None
    made = 0
    for theatre_dir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if wanted is not None and theatre_dir.name.lower() not in wanted:
            continue
        entry = pack_one(root, theatre_dir, out, rebuild=args.rebuild)
        if entry:
            existing[entry["theatre"]] = entry
            made += 1

    if not made:
        log("nothing to package")
        return 1
    index_path.write_text(json.dumps({"packs": existing}, indent=2, sort_keys=True) + "\n",
                          encoding="utf-8")
    log(f"{index_path} ({len(existing)} pack(s), {index_path.stat().st_size} bytes)")
    log("upload the zips and packs.json side by side, then set packs_url in services/radar.yaml")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
