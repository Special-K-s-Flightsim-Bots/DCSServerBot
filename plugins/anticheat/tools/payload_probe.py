"""Read-only probe of a DCS installation's aircraft payload files.

Usage::

    python -m plugins.anticheat.tools.payload_probe --dcs <installation root> --out <json path>

Scans ``UnitPayloads/*.lua`` below the installation, extracts each aircraft type's payload
names and pylon CLSIDs, then scans the installation's lua for a CLSID -> weapon name map.
The installation is never modified.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Any

import luadata

MAX_LUA_BYTES = 25 * 1024 * 1024
MAX_WALK_NODES = 200_000
CLSID_TOKEN = re.compile(r"\{[^{}\s]{4,}\}")
LOCAL_ASSIGN = re.compile(r"^(\s*)local\s+([A-Za-z_]\w*)\s*=", re.MULTILINE)
TRAILING_IDENT = re.compile(r"\n\s*([A-Za-z_]\w*)\s*$")
VALUE_NAME_FIELDS = ("typeName", "name", "displayName")


# --------------------------------------------------------------- lua table loading

def _match_brace(text: str, start: int) -> int | None:
    """Index of the ``}`` matching the ``{`` at ``start``, skipping strings and comments."""
    depth = 0
    i = start
    length = len(text)
    quote: str | None = None
    while i < length:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if text.startswith("--", i):
            newline = text.find("\n", i)
            if newline < 0:
                return None
            i = newline + 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _normalize(text: str) -> str:
    """Turn a DCS ``local name = {...}`` file into the ``name = {...}`` form luadata reads."""
    text = text.lstrip("\ufeff")
    text = LOCAL_ASSIGN.sub(r"\1\2 =", text)
    text = TRAILING_IDENT.sub("", text)
    last = text.rfind("}")
    if last >= 0:
        tail = text[last + 1:].strip()
        if tail and not tail.startswith("--"):
            text = text[:last + 1]
    return text


def load_lua_table(text: str) -> Any:
    """Parse the table literal of a DCS lua file; raises ValueError when it cannot."""
    normalized = _normalize(text)
    try:
        return luadata.unserialize(normalized, "utf-8")
    except Exception:
        pass
    match = re.search(r"=\s*\{", text)
    while match:
        start = text.index("{", match.start())
        end = _match_brace(text, start)
        if end is not None:
            try:
                return luadata.unserialize("data = " + text[start:end + 1], "utf-8")
            except Exception:
                pass
        match = re.search(r"=\s*\{", text, match.end())
    raise ValueError("no lua table literal could be parsed")


def _read_lua(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_LUA_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


# --------------------------------------------------------------- payload scan

def _payload_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for base_name in ("Mods", "CoreMods"):
        base = root / base_name
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in (".git", "__pycache__"))
            if os.path.basename(dirpath).lower() != "unitpayloads":
                continue
            for filename in sorted(filenames):
                if filename.lower().endswith(".lua"):
                    files.append(Path(dirpath) / filename)
            dirnames[:] = []
    return sorted(files)


def _sequence(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value[key] for key in sorted(value, key=lambda k: (not isinstance(k, int), k))]
    return []


def _extract_payload(raw: Any) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    pylon_entries = _sequence(raw.get("pylons"))
    pylons: list[dict] = []
    clsids: list[str] = []
    for index, entry in enumerate(pylon_entries, start=1):
        if not isinstance(entry, dict):
            continue
        clsid = entry.get("CLSID")
        if not isinstance(clsid, str) or not clsid:
            continue
        pylons.append({"pylon": index, "clsid": clsid, "num": entry.get("num")})
        if clsid not in clsids:
            clsids.append(clsid)
    name = raw.get("name")
    return {
        "name": name if isinstance(name, str) else None,
        "clsids": sorted(clsids),
        "pylons": pylons,
    }


def _short_raw(raw: Any, pylon_limit: int = 3) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    pylons = _sequence(raw.get("pylons"))
    return {
        "name": raw.get("name"),
        "keys": sorted(str(key) for key in raw.keys())[:12],
        "pylon_count": len(pylons),
        "pylons": [p for p in pylons[:pylon_limit] if isinstance(p, dict)],
        "truncated": len(pylons) > pylon_limit,
    }


def scan_payloads(root: Path) -> tuple[dict[str, dict], list[dict], list[dict]]:
    aircraft: dict[str, dict] = {}
    samples: list[dict] = []
    errors: list[dict] = []
    for path in _payload_files(root):
        rel = path.relative_to(root).as_posix()
        text = _read_lua(path)
        if text is None:
            errors.append({"path": rel, "error": "unreadable or too large"})
            continue
        try:
            parsed = load_lua_table(text)
        except Exception as ex:  # noqa: BLE001 - a broken mod file is reported, not fatal
            errors.append({"path": rel, "error": str(ex)})
            continue
        parsed = parsed if isinstance(parsed, dict) else {}
        name = parsed.get("name")
        if not isinstance(name, str) or not name:
            name = path.stem
        entry = aircraft.setdefault(name, {"type": name, "files": [], "payloads": [], "clsids": []})
        if rel not in entry["files"]:
            entry["files"].append(rel)
        for raw in _sequence(parsed.get("payloads")):
            payload = _extract_payload(raw)
            entry["payloads"].append(payload)
            for clsid in payload["clsids"]:
                if clsid not in entry["clsids"]:
                    entry["clsids"].append(clsid)
            if len(samples) < 2:
                samples.append({
                    "aircraft": name,
                    "file": rel,
                    "payload": _short_raw(raw),
                })
    for entry in aircraft.values():
        entry["payload_count"] = len(entry["payloads"])
        entry["clsids"] = sorted(entry["clsids"])
    return aircraft, samples, errors


# --------------------------------------------------------------- CLSID -> name map scan

def _iter_mapping_candidates(root: Path, exclude: set[Path]):
    seen: set[Path] = set()
    scripts = root / "Scripts"
    if scripts.is_dir():
        for path in scripts.rglob("*.lua"):
            if path not in exclude:
                seen.add(path)
                yield path
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", "__pycache__"))
        if os.path.basename(dirpath).lower() == "unitpayloads":
            dirnames[:] = []
            continue
        rel_dir = os.path.relpath(dirpath, root).lower()
        weapon_dir = "weapon" in rel_dir
        for filename in sorted(filenames):
            if not filename.lower().endswith(".lua"):
                continue
            path = Path(dirpath) / filename
            if path in seen or path in exclude:
                continue
            if weapon_dir or "weapon" in filename.lower():
                seen.add(path)
                yield path


def _clsids_in_text(text: str, clsids: set[str]) -> set[str]:
    tokens = {match.group(0) for match in CLSID_TOKEN.finditer(text)}
    hits = tokens & clsids
    unframed = {clsid for clsid in clsids
                if not (clsid.startswith("{") and clsid.endswith("}"))}
    if unframed:
        hits |= {clsid for clsid in unframed if clsid in text}
    return hits


def _find_clsid_entries(parsed: Any, clsids: set[str]) -> dict[str, dict]:
    found: dict[str, dict] = {}
    stack: list[tuple[Any, list[str]]] = [(parsed, [])]
    visited = 0
    while stack and visited < MAX_WALK_NODES:
        node, path = stack.pop()
        visited += 1
        if isinstance(node, dict):
            for key, value in node.items():
                key_str = str(key)
                if isinstance(key, str) and key in clsids and key not in found:
                    name = None
                    field = None
                    if isinstance(value, str):
                        name, field = value, "value"
                    elif isinstance(value, dict):
                        for candidate in VALUE_NAME_FIELDS:
                            raw = value.get(candidate)
                            if isinstance(raw, str) and raw:
                                name, field = raw, candidate
                                break
                    found[key] = {"name": name, "field": field,
                                  "path": path + [key_str]}
                if isinstance(value, (dict, list)):
                    stack.append((value, path + [key_str]))
        elif isinstance(node, list):
            for index, value in enumerate(node):
                if isinstance(value, (dict, list)):
                    stack.append((value, path + [str(index)]))
    return found


def scan_mappings(root: Path, clsids: set[str], exclude: set[Path]) -> dict:
    files: list[dict] = []
    if not clsids:
        return {"found": False, "path": None, "best": None, "files": []}
    for path in _iter_mapping_candidates(root, exclude):
        text = _read_lua(path)
        if text is None:
            continue
        hits = _clsids_in_text(text, clsids)
        if not hits:
            continue
        rel = path.relative_to(root).as_posix()
        record: dict[str, Any] = {
            "path": rel,
            "matched_clsids": len(hits),
            "mapped_names": 0,
            "top_level_keys": [],
            "sample": [],
            "parse_error": None,
        }
        try:
            parsed = load_lua_table(text)
        except Exception as ex:  # noqa: BLE001 - report an unparseable candidate
            record["parse_error"] = str(ex)
            files.append(record)
            continue
        if isinstance(parsed, dict):
            record["top_level_keys"] = [str(key) for key in list(parsed.keys())[:20]]
        else:
            record["top_level_keys"] = [f"<{type(parsed).__name__}>"]
        entries = _find_clsid_entries(parsed, clsids)
        record["mapped_names"] = sum(1 for entry in entries.values() if entry["name"])
        record["sample"] = [
            {"clsid": clsid, "name": entry["name"], "field": entry["field"],
             "path": "/".join(entry["path"])}
            for clsid, entry in list(entries.items())[:5]
        ]
        files.append(record)
    files.sort(key=lambda r: (r["matched_clsids"], r["mapped_names"]), reverse=True)
    best = files[0] if files else None
    return {
        "found": best is not None,
        "path": best["path"] if best else None,
        "best": best,
        "files": files,
    }


# --------------------------------------------------------------- entry point

def probe(dcs_root: str | os.PathLike) -> dict:
    root = Path(dcs_root).expanduser().resolve()
    aircraft, samples, errors = scan_payloads(root)
    distinct = sorted({clsid for entry in aircraft.values() for clsid in entry["clsids"]})
    exclude = set(_payload_files(root))
    mapping = scan_mappings(root, set(distinct), exclude)
    return {
        "dcs": str(root),
        "aircraft_count": len(aircraft),
        "aircraft": aircraft,
        "distinct_clsids": distinct,
        "distinct_clsid_count": len(distinct),
        "samples": samples,
        "errors": errors,
        "mapping": mapping,
    }


def format_summary(summary: dict) -> str:
    lines = [f"DCS install: {summary['dcs']}", f"Aircraft scanned: {summary['aircraft_count']}"]
    for name, entry in sorted(summary["aircraft"].items()):
        lines.append(f"  {name}: {entry['payload_count']} payloads, {len(entry['clsids'])} clsids")
    lines.append(f"Distinct CLSIDs: {summary['distinct_clsid_count']}")
    for sample in summary["samples"]:
        lines.append(f"Sample payload ({sample['aircraft']}): {json.dumps(sample['payload'])}")
    mapping = summary["mapping"]
    if mapping["found"]:
        best = mapping["best"]
        lines.append(
            f"CLSID->name map: found in {best['path']} "
            f"({best['matched_clsids']} clsids matched, {best['mapped_names']} named)")
        lines.append(f"  structure: top-level keys {best['top_level_keys']}")
        for item in best["sample"]:
            lines.append(f"  sample: {item['clsid']} -> {item['name']} ({item['field']})")
    else:
        lines.append("CLSID->name map: not found")
    if summary["errors"]:
        lines.append(f"Payload files that failed to parse: {len(summary['errors'])}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Probe a DCS installation's payload files")
    parser.add_argument("--dcs", required=True, help="DCS installation root")
    parser.add_argument("--out", required=True, help="path of the JSON summary to write")
    args = parser.parse_args(argv)
    summary = probe(args.dcs)
    out_path = Path(args.out).expanduser()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, sort_keys=False), encoding="utf-8")
    print(format_summary(summary))
    print(f"JSON written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
