"""The reference sample and the shipped ticket desk are ONE list, pinned field by field.

``plugins.tickets.const.DEFAULT_TYPES`` is the desk an installation offers when it states no
``tickets.yaml`` at all; ``samples/plugins/tickets.yaml`` is the file an operator copies when it
does configure one. Both are read by the same resolver (``plugins.tickets.types``), so a sample
entry is only honest when the shipped list carries the very same ``(id, label, help,
banned_only)`` — an id the sample names and the code does not is a desk a reader cannot file
against, and ``ban`` is the id STORED on every appeal row, so a sample that spells it otherwise
licenses a rename that orphans rows already written.

The comparison is order-insensitive (the sample may sort its own entries) and both sides are
printed on failure, so the drift is readable without opening either file.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from plugins.tickets.const import DEFAULT_TYPES

#: The sample an operator copies, and the repository it lives in.
SAMPLE = Path(__file__).resolve().parent.parent / "samples" / "plugins" / "tickets.yaml"


def _desk(entries) -> list[tuple]:
    """Every entry as ``(id, label, help, banned_only)``, in the order given.

    ``banned_only`` is read the way the resolver reads it — only the boolean ``true`` declares it,
    and an absent key is ``False``. Every other field is taken verbatim: a missing ``help`` stays
    ``None`` rather than becoming ``""``, because an absent key IS the drift this pin looks for.
    """
    return [(entry.get("id"), entry.get("label"), entry.get("help"),
             entry.get("banned_only", False) is True) for entry in entries]


def _rendered(entries) -> str:
    """*entries* one per line, indented, in the shape of the tuple the pin compares."""
    return "".join(f"\n    {entry!r}" for entry in entries) or "\n    (none)"


def test_the_sample_desk_equals_the_shipped_default_types():
    """``samples/plugins/tickets.yaml`` offers the shipped desk — same ids, labels, help, flags."""
    document = yaml.safe_load(SAMPLE.read_text(encoding="utf-8"))
    shipped = sorted(_desk(DEFAULT_TYPES), key=repr)
    documented = sorted(_desk(document["DEFAULT"]["types"]), key=repr)

    assert documented == shipped, (
        "the sample desk and the shipped defaults disagree.\n"
        f"  shipped, plugins/tickets/const.py DEFAULT_TYPES:{_rendered(shipped)}\n"
        f"  sample, samples/plugins/tickets.yaml DEFAULT.types:{_rendered(documented)}\n"
        "  a sample entry the code does not ship is a type an operator configures and the "
        "resolver then refuses; an id the code does ship and the sample renames breaks the "
        "stored key on every existing row.")
