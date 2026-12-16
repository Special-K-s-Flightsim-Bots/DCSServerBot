"""The attachment store: the ONE validator, writer and reader of the files a ticket carries.

A ticket's files live on disk, one folder per ticket — ``<root>/<ticket_id>/`` — under a name this
module GENERATES (``uuid4().hex`` plus the validated suffix). The client's own name never becomes a
path: it is validated against a closed suffix list and then only ever stored in the database, where
it is the name a download answers with (through :mod:`core.http_names`, never interpolated into a
header).

Two rules are what make the store safe to point at a directory the operator owns:

* a name that could escape the root is REFUSED before anything is created — an absolute path, a
  separator, ``..``, a NUL, or any control/bidirectional character (a bidi override makes a file lie
  about its own extension, and a NUL truncates it inside C);
* the write is EXCLUSIVE (``xb``), and a call only ever removes the file IT created: a collision is
  the one failure that must leave the other file alone, and every other failure unlinks.

The three caps are three checks because a surface can lie in three places: the DECLARED length is
refused before a byte is read, a part's OWN size is refused before a file is created, and a chunked
read is refused on its RUNNING TOTAL while its partial file is removed.
"""
from __future__ import annotations

import inspect
import logging
import os
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Iterable, Mapping

from core import get_translation
from core.http_names import content_disposition

from .const import ATTACH_DEFAULTS, ATTACH_RANGE, ATTACH_SUFFIXES

log = logging.getLogger(__name__)
_ = get_translation(__name__.split('.')[1])

#: The accepted suffixes as one sentence, for the refusal that has to name them.
SUFFIX_LIST = " ".join(ATTACH_SUFFIXES)

#: How much one read of a surface's part asks for.
CHUNK = 64 * 1024

#: The longest client name that is stored: a description, not a document.
MAX_NAME = 255

#: What one multipart body may carry ON TOP of every file a call may accept: the text fields and the
#: multipart envelope's own boundaries.
BODY_ALLOWANCE = 1024 * 1024

#: A drive letter in front of a name (``C:acmi.txt``) — ``os.path.isabs`` says no on POSIX.
_DRIVE = re.compile(r"^[A-Za-z]:")

NO_NAME = _("A file must have a name.")
NAME_IS_A_PATH = _("'{}' cannot be attached: only a plain file name is accepted.")
NAME_HAS_CONTROL = _("'{}' cannot be attached: its name contains control or bidirectional "
                     "characters.")
NAME_TOO_LONG = _("'{}' cannot be attached: its name is longer than {} characters.")
UNKNOWN_SUFFIX = _("'{}' cannot be attached: only these file types are accepted: {}.")
TOO_BIG = _("'{}' cannot be attached: a single file may hold at most {} MB.")
TOO_MANY = _("A ticket may hold at most {} attachments.")
OUTSIDE_ROOT = _("'{}' cannot be attached: its folder is outside the attachment store.")


class FileRefused(Exception):
    """An upload this store refuses, carrying the one sentence a surface renders.

    The message NAMES the file it refused, so a surface can show the reporter exactly which of the
    files it picked was the problem. A caller that catches this refuses the WHOLE call: a ticket with
    a silently dropped attachment is worse than a ticket that was not filed.
    """


@dataclass(slots=True)
class Upload:
    """One incoming file, as the surfaces hand it over.

    ``data`` is whatever the surface has: the bytes, an iterable of them, an object whose ``read``
    answers bytes (sync, or an awaitable sync-or-async one), or an async iterable. ``declared_size``
    is what the surface CLAIMED; the store checks it and then checks the bytes it really reads.
    """

    filename: str
    data: Any = None
    declared_size: int | None = None
    mime: str = ""

    @classmethod
    def from_part(cls, part: Any) -> "Upload":
        """The upload of ONE surface part — a Starlette ``UploadFile``, a Discord attachment…"""
        return cls(
            filename=str(getattr(part, "filename", None) or getattr(part, "name", "") or ""),
            data=part,
            declared_size=_declared(part),
            mime=str(getattr(part, "content_type", None) or getattr(part, "mime", "") or ""),
        )


@dataclass(frozen=True, slots=True)
class Stored:
    """One file that reached the disk: what the database row is built from."""

    filename: str
    stored_name: str
    size_bytes: int
    mime: str
    path: Path = field(compare=False)


def chosen(parts: Iterable[Any]) -> list[Any]:
    """The parts a submit really carries: a file input the sender left empty is NOT a file.

    A browser submits the input's part even when nothing was picked, with an empty name and no
    bytes, so a plain submit would otherwise be refused for a file that does not exist. Every
    surface passes its parts through this one filter, so "no file chosen" means the same thing
    on all of them.
    """
    return [part for part in (parts or ()) if str(getattr(part, "filename", "") or "").strip()]


def _declared(part: Any) -> int | None:
    """The length *part* claims, or ``None`` when it claims nothing usable."""
    for attribute in ("size", "declared_size", "length"):
        value = getattr(part, attribute, None)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _forbidden(character: str) -> bool:
    """Whether *character* is one a stored name may never carry: a C0/C1 control or a format mark."""
    return unicodedata.category(character) in ("Cc", "Cf", "Cs")


# ------------------------------------------------------------------------------ the configuration

def settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``attachments`` block, completed from the shipped defaults.

    A stated value that cannot be used (a cap of 0 MB, a batch written as text, an empty directory)
    is refused with a WARNING and the shipped value applies: a store nobody can upload into would be
    worse than the default, and an unbounded one would let a crafted body fill the disk.
    """
    resolved: dict[str, Any] = dict(ATTACH_DEFAULTS)
    block = config.get("attachments") if isinstance(config, Mapping) else None
    if not isinstance(block, Mapping):
        return resolved
    directory = block.get("dir")
    if directory is not None:
        stated = str(directory or "").strip()
        if stated:
            resolved["dir"] = stated
        else:
            log.warning("tickets: attachments.dir is empty - the shipped directory %s applies.",
                        ATTACH_DEFAULTS["dir"])
    for name, (low, high) in ATTACH_RANGE.items():
        value = block.get(name)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            log.warning("tickets: attachments.%s must be a whole number between %d and %d - the "
                        "shipped value of %s applies.", name, low, high, ATTACH_DEFAULTS[name])
            continue
        resolved[name] = value
    return resolved


def root(config: Mapping[str, Any] | None) -> Path:
    """The store's root directory — relative paths resolve against the process's working directory,
    which is the installation folder the bot is started from."""
    return Path(str(settings(config)["dir"]))


def max_bytes(settings_block: Mapping[str, Any]) -> int:
    """The per-file cap, in bytes, of one resolved settings block."""
    return int(settings_block["max_file_mb"]) * 1024 * 1024


def body_cap(settings_block: Mapping[str, Any]) -> int:
    """The largest multipart body one call may READ, in bytes, by its declared length.

    The worst case of one call is every file it may carry at the per-file cap, plus
    :data:`BODY_ALLOWANCE` for the text fields and the multipart boundaries. A surface refuses a
    longer body BEFORE it parses the form, because a multipart part is spooled to disk as it is read.
    """
    return int(settings_block["max_files"]) * max_bytes(settings_block) + BODY_ALLOWANCE


# ---------------------------------------------------------------------------- names and refusals

def validate_name(name: Any) -> tuple[str, str]:
    """``(name, suffix)`` for a client name this store accepts, or :class:`FileRefused`.

    The suffix is answered LOWER-CASED: the closed list is the allow-list, so a client that shouts
    its extension is admitted and stored as the list spells it.
    """
    text = str(name if name is not None else "").strip()
    if not text:
        raise FileRefused(NO_NAME)
    if any(_forbidden(character) for character in text):
        raise FileRefused(NAME_HAS_CONTROL.format(text))
    if (os.path.isabs(text) or text.startswith(("/", "\\")) or _DRIVE.match(text)
            or "/" in text or "\\" in text
            or (os.sep and os.sep in text) or (os.altsep and os.altsep in text)
            or ".." in text):
        raise FileRefused(NAME_IS_A_PATH.format(text))
    if len(text) > MAX_NAME:
        raise FileRefused(NAME_TOO_LONG.format(text, MAX_NAME))
    suffix = os.path.splitext(text)[1].lower()
    if suffix not in ATTACH_SUFFIXES:
        raise FileRefused(UNKNOWN_SUFFIX.format(text, SUFFIX_LIST))
    return text, suffix


def new_name(suffix: str) -> str:
    """The name a file is STORED under: a fresh uuid4 in hex plus the validated suffix."""
    return f"{uuid.uuid4().hex}{suffix}"


def check(uploads: Iterable[Any] | None, settings_block: Mapping[str, Any]) -> list[Upload]:
    """The uploads of one call, validated without touching the disk, or :class:`FileRefused`.

    Every refusal that needs no file read happens HERE — an empty or unreachable name, a suffix
    outside the list, a batch over the per-ticket cap and a declared length over the per-file cap —
    so a caller refuses before it opens a transaction or creates a directory.
    """
    batch = [entry if isinstance(entry, Upload) else Upload.from_part(entry)
             for entry in (uploads or ())]
    if not batch:
        return []
    if len(batch) > int(settings_block["max_files"]):
        raise FileRefused(TOO_MANY.format(settings_block["max_files"]))
    cap = max_bytes(settings_block)
    cap_mb = int(settings_block["max_file_mb"])
    for entry in batch:
        name, _suffix = validate_name(entry.filename)
        declared = entry.declared_size
        if declared is not None and int(declared) > cap:
            raise FileRefused(TOO_BIG.format(name, cap_mb))
        body = entry.data
        if isinstance(body, (bytes, bytearray, memoryview)) and len(body) > cap:
            raise FileRefused(TOO_BIG.format(name, cap_mb))
    return batch


# ------------------------------------------------------------------------------------ the writer

async def store(ticket_id: int, upload: Upload, *, root: Path, max_file_mb: int) -> Stored:
    """Write ONE file into the ticket's folder and answer what the database row needs.

    Exclusive creation, a parent compared by its REAL path with the root's, and a running total over
    whatever the part answers: a part that lies about its length is stopped mid-read and its partial
    file removed. ``FileExistsError`` is the one failure that does NOT unlink.
    """
    name, suffix = validate_name(upload.filename)
    cap = int(max_file_mb) * 1024 * 1024
    if upload.declared_size is not None and int(upload.declared_size) > cap:
        raise FileRefused(TOO_BIG.format(name, int(max_file_mb)))
    body = upload.data
    if isinstance(body, (bytes, bytearray, memoryview)) and len(body) > cap:
        raise FileRefused(TOO_BIG.format(name, int(max_file_mb)))
    folder = _ticket_folder(Path(root), ticket_id, name)
    stored_name = new_name(suffix)
    path = folder / stored_name
    total = 0
    handle = open(path, "xb")
    try:
        with handle:
            async for chunk in _chunks(body):
                total += len(chunk)
                if total > cap:
                    raise FileRefused(TOO_BIG.format(name, int(max_file_mb)))
                handle.write(chunk)
    except BaseException:
        discard(path)
        raise
    if upload.declared_size is not None and total < int(upload.declared_size):
        log.debug("tickets: %s declared %s bytes and answered %s", name, upload.declared_size,
                  total)
    return Stored(filename=name, stored_name=stored_name, size_bytes=total, mime=upload.mime,
                  path=path)


def _ticket_folder(root: Path, ticket_id: int, name: str) -> Path:
    """Create and answer ``<root>/<ticket_id>/``, refusing a folder that resolves outside the root."""
    real_root = root.resolve()
    folder = real_root / str(int(ticket_id))
    folder.mkdir(parents=True, exist_ok=True)
    resolved = folder.resolve()
    if resolved != real_root and real_root not in resolved.parents:
        raise FileRefused(OUTSIDE_ROOT.format(name))
    return resolved


async def _chunks(data: Any) -> AsyncIterator[bytes]:
    """Whatever the surface handed over, as byte chunks — the one read the writer performs."""
    if data is None:
        return
    if isinstance(data, (bytes, bytearray, memoryview)):
        yield bytes(data)
        return
    reader = getattr(data, "read", None)
    if callable(reader):
        while True:
            chunk = reader(CHUNK)
            if inspect.isawaitable(chunk):
                chunk = await chunk
            if not chunk:
                return
            yield chunk if isinstance(chunk, bytes) else bytes(chunk)
    iterate = getattr(data, "__aiter__", None)
    if callable(iterate):
        async for chunk in data:
            yield chunk if isinstance(chunk, bytes) else bytes(chunk)
        return
    for chunk in data:
        yield chunk if isinstance(chunk, bytes) else bytes(chunk)


# ------------------------------------------------------------------------------------ the reader

def absolute(root: Path, ticket_id: int, stored_name: Any) -> Path | None:
    """The on-disk path of a STORED name, or ``None`` when it is not one this store can have made.

    The download route is handed a name out of the database, so this is the second lock: a name with
    a separator, a dot-dot or an empty body answers ``None`` — never a path outside the root. The
    answer is the RESOLVED path, the one containment was checked on: a stored name that a symlink
    has turned into a file outside the root is refused, and no caller can open the unchecked path.
    """
    name = str(stored_name if stored_name is not None else "").strip()
    if not name or "/" in name or "\\" in name or ".." in name or "\x00" in name:
        return None
    try:
        real_root = Path(root).resolve()
        path = real_root / str(int(ticket_id)) / name
    except (TypeError, ValueError):
        return None
    resolved = path.resolve()
    return resolved if real_root in resolved.parents else None


def header(filename: Any) -> str:
    """The ``Content-Disposition`` value naming *filename* — the ORIGINAL name, never interpolated."""
    return content_disposition(filename)


def discard(path: Path | None) -> None:
    """Remove ONE stored file; a file that is already gone is a DEBUG line, never a failure."""
    if path is None:
        return
    try:
        Path(path).unlink()
    except FileNotFoundError:
        log.debug("tickets: the attachment %s was already gone", path)
    except OSError:
        log.warning("tickets: the attachment %s could not be removed", path, exc_info=True)


def discard_all(root: Path, ticket_id: int, stored_names: Iterable[Any]) -> None:
    """Remove every stored file a ticket still holds — what a close calls once it has committed."""
    for stored_name in stored_names:
        discard(absolute(root, ticket_id, stored_name))
