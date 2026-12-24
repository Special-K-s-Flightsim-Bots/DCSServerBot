"""Read the Foothold files-only release envelope and build a certified mission copy."""

from __future__ import annotations

import io
import json
import re
import zipfile
from copy import copy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import PurePosixPath

from . import configdoc

MAX_ENVELOPE_BYTES = 1024 * 1024
MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
MAX_MISSION_BYTES = 128 * 1024 * 1024
MAX_EXPANDED_BYTES = 384 * 1024 * 1024
MAX_MEMBER_BYTES = 64 * 1024 * 1024
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_TAG_RE = re.compile(r"v[0-9]+(?:\.[0-9]+){1,3}")
_RELEASE_LUA_DIR = "l10n/DEFAULT/"
_CONFIGS = {"Foothold Config.lua", "Foothold Config WW2.lua"}


@dataclass(frozen=True)
class Member:
    name: str
    length: int
    digest: str


@dataclass(frozen=True)
class Blob:
    member: Member
    role: str


@dataclass(frozen=True)
class Replacement:
    path: str
    blob: str
    resource_key: str
    config: str | None


@dataclass(frozen=True)
class Source:
    release: str
    version: str
    digest: str
    scripts: tuple[Member, ...]


@dataclass(frozen=True)
class Target:
    family: str
    theatre: str
    version: str
    resource_proof: str
    replacements: tuple[Replacement, ...]
    sources: tuple[Source, ...]


@dataclass(frozen=True)
class Envelope:
    release: str
    payload: Member
    contract: bytes
    blobs: dict[str, Blob]
    targets: tuple[Target, ...]


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _text(value) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Missing text in the files-only manifest.")
    return value


def _hash(value) -> str:
    value = _text(value)
    if not _HASH_RE.fullmatch(value):
        raise ValueError("Invalid SHA-256 digest in the files-only manifest.")
    return value


def _version(value) -> tuple[int, ...]:
    value = _text(value).removeprefix("v")
    if len(value) > 24 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", value):
        raise ValueError("Invalid version in the files-only manifest.")
    return tuple(map(int, value.split(".")))


def _path(value) -> str:
    value = _text(value)
    if ("\\" in value or ":" in value or "\x00" in value or len(value) > 4096
            or any(part in ("", ".", "..") for part in value.split("/"))):
        raise ValueError("Unsafe member path in a Foothold archive.")
    return value


def _member(value: dict, key: str, *, maximum: int = MAX_MEMBER_BYTES) -> Member:
    length = value["length"]
    if type(length) is not int or not 0 <= length <= maximum:
        raise ValueError("Invalid member size in the files-only manifest.")
    return Member(_path(value[key]), length, _hash(value["sha256"]))


def _array(value, maximum: int) -> list:
    if not isinstance(value, list) or not 1 <= len(value) <= maximum:
        raise ValueError("Invalid list in the files-only manifest.")
    return value


def _object(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key in the files-only manifest.")
    return result


def _raw_contract(text: str, decoder: json.JSONDecoder) -> bytes:
    """Find the exact contract value in an already decoded top-level object."""
    pos = text.index("{") + 1
    while True:
        key, end = decoder.raw_decode(text, pos + len(text[pos:]) - len(text[pos:].lstrip()))
        pos = text.index(":", end) + 1
        start = pos + len(text[pos:]) - len(text[pos:].lstrip())
        _, end = decoder.raw_decode(text, start)
        if key == "contract":
            return text[start:end].encode("utf-8")
        pos = text.index(",", end) + 1


def parse_envelope(data: bytes, release: str) -> Envelope:
    """Decode a versioned manifest without reformatting its hashed contract."""
    if len(data) > MAX_ENVELOPE_BYTES or not _TAG_RE.fullmatch(release):
        raise ValueError("Invalid Foothold release or manifest size.")
    text = data.decode("utf-8")
    decoder = json.JSONDecoder(object_pairs_hook=_object)
    try:
        root = decoder.decode(text)
        if (root["schemaVersion"] != 1 or root["kind"] != "foothold-files-envelope"
                or root["releaseTag"] != release):
            raise ValueError("Unsupported files-only release manifest.")
        contract = root["contract"]
        contract_bytes = _raw_contract(text, decoder)
        if (digest(contract_bytes) != _hash(root["contractSha256"]) or contract["schemaVersion"] != 1
                or contract["kind"] != "foothold-files" or contract["releaseTag"] != release
                or contract["comparisonPolicyId"] != "foothold-author-files-v1"):
            raise ValueError("The files-only contract failed validation.")
        payload = _member(root["payload"], "name", maximum=MAX_PAYLOAD_BYTES)
        if not payload.length or payload.name != f"Foothold-files-{release}.zip":
            raise ValueError("Unexpected files-only payload name or length.")
        blobs = {}
        for item in _array(contract["blobs"], 4096):
            name = _text(item["id"])
            member = _member(item, "entry")
            role = item["role"]
            if name in blobs or role not in ("script", "config", "compat-mission", "compat-resource-map"):
                raise ValueError("Duplicate or unknown payload blob.")
            blobs[name] = Blob(member, role)
        if len({blob.member.name.casefold() for blob in blobs.values()}) != len(blobs):
            raise ValueError("Duplicate payload member.")
        targets = tuple(_target(item, blobs) for item in _array(contract["targets"], 256))
        if len({target.family for target in targets}) != len(targets):
            raise ValueError("Duplicate files-only target.")
        return Envelope(release, payload, contract_bytes, blobs, targets)
    except (AttributeError, KeyError, TypeError, RecursionError) as error:
        raise ValueError("Malformed files-only manifest.") from error


def _target(data: dict, blobs: dict[str, Blob]) -> Target:
    family = _text(data["familyId"])
    theatre = _text(data["theatre"])
    layout = _text(data["baseLayoutId"])
    version = _text(data["targetScriptVersion"])
    target_version = _version(version)
    _hash(data["authorTargetMizSha256"])
    resource_proof = data["resourceMapProof"]
    if (blobs[data["missionProof"]].role != "compat-mission"
            or blobs[resource_proof].role != "compat-resource-map"):
        raise ValueError("Invalid files-only proof declaration.")
    replacements = []
    paths = set()
    keys = set()
    for item in _array(data["replacements"], 4096):
        path = _path(item["memberPath"])
        key = _text(item["resourceKey"])
        name = _text(item["blobId"])
        config = item["configVariant"]
        if (path.casefold() in paths or key in keys or not path.startswith(_RELEASE_LUA_DIR)
                or not path.endswith(".lua") or blobs[name].role != ("config" if config is not None else "script")
                or (config is not None and (config not in _CONFIGS or PurePosixPath(path).name != config))
                or (config is None and PurePosixPath(path).name in _CONFIGS)):
            raise ValueError("Invalid files-only replacement.")
        paths.add(path.casefold())
        keys.add(key)
        replacements.append(Replacement(path, name, key, config))
    sources = []
    for item in _array(data["supportedSources"], 256):
        release = _text(item["sourceReleaseTag"])
        source_version = _text(item["scriptVersion"])
        if (not _TAG_RE.fullmatch(release) or _version(source_version) >= target_version
                or item["baseLayoutId"] != layout):
            raise ValueError("Invalid files-only source transition.")
        scripts = tuple(_member(script, "memberPath") for script in _array(item["scriptMembers"], 4096))
        if (len({script.name.casefold() for script in scripts}) != len(scripts)
                or any(not script.name.endswith(".lua") or PurePosixPath(script.name).name in _CONFIGS
                       for script in scripts)):
            raise ValueError("Invalid files-only script set.")
        sources.append(Source(release, source_version, _hash(item["authorSourceMizSha256"]), scripts))
    if len({(source.release, source.version) for source in sources}) != len(sources):
        raise ValueError("Duplicate files-only source transition.")
    return Target(family, theatre, version, resource_proof, tuple(replacements), tuple(sources))


def match_source(envelope: Envelope, mission: bytes) -> tuple[Target, Source] | None:
    """Require the digest of a complete publisher-certified source mission."""
    if not 0 < len(mission) <= MAX_MISSION_BYTES:
        return None
    mission_digest = digest(mission)
    matches = [(target, source) for target in envelope.targets for source in target.sources
               if source.digest == mission_digest]
    return matches[0] if len(matches) == 1 else None


def _members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    entries = archive.infolist()
    if (len(entries) > 8192 or sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES
            or any(entry.file_size > MAX_MEMBER_BYTES for entry in entries)):
        raise ValueError("The Foothold archive exceeds the supported size.")
    if len({entry.filename.casefold() for entry in entries}) != len(entries):
        raise ValueError("Duplicate Foothold archive member.")
    return {entry.filename: entry for entry in entries}


def _verify(member: Member, data: bytes) -> None:
    if len(data) != member.length or digest(data) != member.digest:
        raise ValueError(f"{member.name} does not match the published digest.")


def _read(archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo], member: Member) -> bytes:
    entry = entries.get(member.name)
    if entry is None or entry.file_size != member.length:
        raise ValueError(f"Missing or changed Foothold archive member: {member.name}.")
    data = archive.read(entry)
    _verify(member, data)
    return data


def _payload_blobs(envelope: Envelope, payload: bytes) -> dict[str, bytes]:
    _verify(envelope.payload, payload)
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        entries = _members(archive)
        declared = {blob.member.name for blob in envelope.blobs.values()}
        if set(entries) != declared | {"contract.json"}:
            raise ValueError("The payload archive has unexpected members.")
        if (entries["contract.json"].file_size != len(envelope.contract)
                or archive.read("contract.json") != envelope.contract):
            raise ValueError("The payload contract differs from the release manifest.")
        return {key: _read(archive, entries, blob.member) for key, blob in envelope.blobs.items()}


def _resource_map(data: bytes) -> dict:
    doc = configdoc.parse(data.decode("utf-8-sig"))
    value = doc.setting("mapResource").value
    if not isinstance(value, dict):
        raise ValueError("Invalid Foothold resource map.")
    return value


def write_copy(archive, entries, replacements: dict[str, bytes]) -> bytes:
    """Repack already validated replacements, retaining unrelated members and ZIP attributes."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as updated:
        updated.comment = archive.comment
        for path, entry in entries.items():
            data = replacements[path] if path in replacements else archive.read(entry)
            updated.writestr(copy(entry), data)
        for path in replacements.keys() - entries.keys():
            updated.writestr(path, replacements[path])
    if output.tell() > MAX_MISSION_BYTES:
        raise ValueError("The updated mission exceeds the supported size.")
    with zipfile.ZipFile(output) as updated:
        if set(_members(updated)) != entries.keys() | replacements.keys() or updated.testzip() is not None:
            raise ValueError("The updated mission failed archive verification.")
        for path, data in replacements.items():
            if updated.read(path) != data:
                raise ValueError(f"Could not verify {path} in the updated mission.")
    return output.getvalue()


def build_copy(envelope: Envelope, payload: bytes, mission: bytes) -> bytes:
    """Build a side-by-side update. Replace published Lua members only."""
    match = match_source(envelope, mission)
    if match is None:
        raise ValueError("This mission is not an exact source listed in foothold-files.json.")
    target, source = match
    try:
        blobs = _payload_blobs(envelope, payload)
        certified = _resource_map(blobs[target.resource_proof])
        with zipfile.ZipFile(io.BytesIO(mission)) as archive:
            entries = _members(archive)
            for script in source.scripts:
                _read(archive, entries, script)
            resources = _resource_map(archive.read("l10n/DEFAULT/mapResource"))
            replacements = {}
            for replacement in target.replacements:
                if replacement.path not in entries:
                    raise ValueError(f"The mission does not contain {replacement.path}.")
                name = replacement.path.removeprefix(_RELEASE_LUA_DIR)
                if (resources.get(replacement.resource_key) != name
                        or certified.get(replacement.resource_key) != name):
                    raise ValueError(f"The mission's resource key is not bound to {replacement.path}.")
                blob = blobs[replacement.blob]
                if replacement.config:
                    doc = configdoc.parse(blob.decode("utf-8-sig"))
                    release_stamp = doc.stamps.get("release")
                    if release_stamp is None or release_stamp.value != envelope.release:
                        raise ValueError("The replacement Config has the wrong release stamp.")
                replacements[replacement.path] = blob
            return write_copy(archive, entries, replacements)
    except (KeyError, zipfile.BadZipFile, NotImplementedError, RuntimeError) as error:
        raise ValueError("The Foothold mission or payload archive could not be read.") from error

