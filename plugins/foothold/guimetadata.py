"""Minimal hand-authored GUI metadata for a Foothold ``Config.lua``.

Keeps the desktop Manager's choice fallbacks and display-name formatting. Help text
lives in the Config file's own comments.

``METADATA`` is the override layer: its choices win over every other source. The known maps
hold the scoped and keyed choices the Manager derives when the description carries no list;
each entry is ``(display, literal kind)`` where the kind is ``"string"``, ``"boolean"`` or
``"number"``.
"""

from __future__ import annotations

import re

_KEY_SEPARATORS = re.compile(r"[_\.]+")
_WORD_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TITLE_WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
_FIRST_LETTER = re.compile(r"[^\W\d_]")
_ACRONYMS = (
    ("Ai ", "AI "),
    ("Ctld", "CTLD"),
    ("Csar", "CSAR"),
    ("Pve", "PVE"),
    ("Ewrs", "EWRS"),
    ("Samon Mfd", "SAM On MFD"),
    ("Sa10", "SA-10"),
    ("Sa11", "SA-11"),
    ("Sa15", "SA-15"),
    ("A10", "A-10"),
    ("C130", "C-130"),
)


def tuple_field_names(comments: list[str]) -> tuple[str, ...]:
    """The desktop takes positional columns from a { field, field, ... } description."""
    match = re.search(r"\{\s*([A-Za-z0-9_,\s]+)\s*\}", "\n".join(comments))
    if not match:
        return ()
    return tuple(_WORD_BOUNDARY.sub(" ", name.strip()).title().replace("Ctld", "CTLD")
                 for name in match[1].split(",") if name.strip())


def humanize_key(key: str) -> str:
    """Match ConfigEntry.HumanizeKey in the desktop Manager."""
    words = _WORD_BOUNDARY.sub(" ", _KEY_SEPARATORS.sub(" ", key)).lower()
    label = _TITLE_WORD.sub(
        lambda word: _FIRST_LETTER.sub(lambda letter: letter[0].upper(), word[0], count=1), words,
    )
    for source, replacement in _ACRONYMS:
        label = label.replace(source, replacement)
    return label


def setting_label(key: str, inline: str | None, *, override: str | None = None,
                  parent: str = "") -> str:
    """Use desktop label precedence and preserve authored child identifiers."""
    if override or inline:
        return override or inline
    if parent:
        return f"{humanize_key(parent)}: {key.removeprefix(parent + '.')}"
    return humanize_key(key)

#: Setting key -> metadata entry. Only ``choices`` is modelled.
METADATA: dict[str, dict[str, tuple[str, ...]]] = {
    "Era": {"choices": ("Modern", "Coldwar", "Gulfwar", "Vietnam")},
    "FootholdLocale": {
        "choices": ("EN", "DE", "FR", "ES", "RU", "PT-BR", "TR", "IT", "zh-CN", "zh-TW"),
    },
    "CapDifficulty": {"choices": ("easy", "medium", "hard")},
}

#: Scoped known choices checked before the description heuristic.
SCOPED_KNOWN: dict[str, tuple[tuple[str, str], ...]] = {
    "ewrs_defaultReference": (("self", "string"), ("bulls", "string")),
    "ewrs_defaultMeasurements": (("imperial", "string"), ("metric", "string")),
    "ewrs_maxRangeKm": tuple(
        (value, "number") for value in ("10", "20", "40", "60", "80", "100", "150")
    ),
    "ewrs_maxRangeNm": tuple(
        (value, "number") for value in ("5", "10", "20", "40", "60", "80", "100")
    ),
}

_DIFFICULTY_KEYS = (
    "CapDifficulty", "CasDifficulty", "SeadDifficulty", "RunwayStrikeDifficulty",
    "FriendlyCapSupport", "FriendlyCasSupport", "FriendlySeadSupport",
    "RedReactiveDifficulty",
)

#: Keyed known choices appended after the description heuristic.
KNOWN: dict[str, tuple[tuple[str, str], ...]] = {
    **{key: (("easy", "string"), ("medium", "string"), ("hard", "string"))
       for key in _DIFFICULTY_KEYS},
    "HideSAMOnMFD": (("false", "boolean"), ("true", "boolean"), ("random", "string")),
    "Era": tuple(
        (era, "string") for era in ("Modern", "Coldwar", "Gulfwar", "Vietnam")
    ),
}


def choices_for(key: str) -> tuple[str, ...]:
    """Return the metadata choice names for *key*, or an empty tuple when absent."""
    entry = METADATA.get(key)
    if not entry:
        return ()
    return tuple(entry.get("choices", ()))


def scoped_known_for(key: str) -> tuple[tuple[str, str], ...]:
    """Return the scoped known choices for *key* as ``(display, kind)`` pairs."""
    return SCOPED_KNOWN.get(key, ())


def known_for(key: str) -> tuple[tuple[str, str], ...]:
    """Return the keyed known choices for *key* as ``(display, kind)`` pairs."""
    return KNOWN.get(key, ())
