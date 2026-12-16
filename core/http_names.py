"""Header-safe download names for ``Content-Disposition``.

A stored recording, mission or log name is not header material: the plain ``filename=`` token
travels inside double quotes, so a ``"`` in the name ends the value early and a CR or LF makes the
whole response header illegal (the client sees a 500 or a dropped connection). :func:`content_disposition`
builds the value every download route answers with — the plain form carries only ``[A-Za-z0-9._-]``,
and the RFC 6266 ``filename*=UTF-8''…`` parameter carries the original whenever the plain form had to
drop something, so a non-ASCII name still arrives readable.

This module imports nothing from the application, so both ``core/`` and ``services/webservice/`` can
use it without an import cycle.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

#: Everything a plain ``filename=`` token may carry; every other character is stripped.
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")

#: The name a plain token falls back to when nothing survived the strip.
DEFAULT_DOWNLOAD_NAME = "download"


def safe_name(name: Any, fallback: str = DEFAULT_DOWNLOAD_NAME) -> str:
    """The plain-file-name form of *name*: only ``[A-Za-z0-9._-]``, never empty.

    Leading and trailing dots and underscores are dropped (they hide a file or confuse a listing),
    and a name with nothing left answers *fallback*.
    """
    plain = _UNSAFE.sub("", str(name or "").strip()).strip("._")
    return plain or fallback


def content_disposition(name: Any, fallback: str = DEFAULT_DOWNLOAD_NAME,
                        disposition: str = "attachment") -> str:
    """A legal ``Content-Disposition`` value naming *name*, with at most one pair of quotes.

    The ``filename=`` token is :func:`safe_name`'s answer; the percent-encoded ``filename*=``
    parameter is added only when the plain token differs from the name it was built from.
    """
    original = str(name or "").strip()
    plain = safe_name(original, fallback)
    value = f'{disposition}; filename="{plain}"'
    if original and plain != original:
        value += f"; filename*=UTF-8''{quote(original, safe='')}"
    return value
