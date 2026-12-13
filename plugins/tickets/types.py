"""The ticket TYPE list — one config list, one reader, one validation.

Every surface that offers the types (the Discord panel, the console's column, the site's picker, the
``ticket_types`` action) reads THIS module, so a config edit reaches all of them and no second list
can drift. :func:`resolve` is the only validation: a duplicate id, an empty label, an over-long help
or a shape that is not a list of ``{id, label, help, banned_only}`` is a WARNING plus an EMPTY answer
— the fail-closed answer for a render, never an exception a page would turn into a 500. An entry's
``banned_only`` is optional and read as ``true`` only when it IS the boolean true.

Two absences are different answers, deliberately:

* the config states NO ``types`` key — the shipped default list applies (a fresh install with no
  ``tickets.yaml`` must still offer types);
* the config STATES a ``types`` list that cannot be used — the answer is empty, because a half-read
  list would show the reporter one thing and store another.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping

from . import gate
from .const import DEFAULT_LIMITS, DEFAULT_TYPES, LIMIT_RANGE, TYPE_FIELD_MAX

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TicketType:
    """One selectable kind of ticket: the stored key, its label and the per-type help text.

    ``banned_only`` declares that the type only makes sense for a player who IS banned — an appeal.
    The declaration is a FACT about the type; which caller is offered it is decided by the surface
    (``plugins.tickets.actions``), never here.
    """

    id: str
    label: str
    help: str = ""
    banned_only: bool = False

    def to_dict(self) -> dict:
        return {"id": self.id, "label": self.label, "help": self.help,
                "banned_only": self.banned_only}


def _text(value: Any) -> str:
    """*value* as a single line of text — surrounding whitespace removed, inner runs collapsed."""
    return " ".join(str(value or "").split())


def _validated(raw: Any, where: str) -> list[TicketType]:
    """*raw* as a typed list, or an empty one with the reason in a WARNING."""
    if not isinstance(raw, (list, tuple)) or not raw:
        log.warning("tickets: %s is not a non-empty list of types - no ticket type is offered.", where)
        return []
    found: list[TicketType] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            log.warning("tickets: %s[%d] is not a mapping with id/label/help - no ticket type is "
                        "offered.", where, index)
            return []
        identifier = _text(entry.get("id"))
        label = _text(entry.get("label"))
        help_text = _text(entry.get("help"))
        if not identifier:
            log.warning("tickets: %s[%d] carries no id - no ticket type is offered.", where, index)
            return []
        if not label:
            log.warning("tickets: %s[%d] (%s) carries no label - no ticket type is offered.",
                        where, index, identifier)
            return []
        if len(identifier) > TYPE_FIELD_MAX["id"]:
            log.warning("tickets: %s[%d] has an id longer than %d characters - no ticket type is "
                        "offered.", where, index, TYPE_FIELD_MAX["id"])
            return []
        if len(label) > TYPE_FIELD_MAX["label"]:
            log.warning("tickets: the label of type '%s' is longer than %d characters - no ticket "
                        "type is offered.", identifier, TYPE_FIELD_MAX["label"])
            return []
        if len(help_text) > TYPE_FIELD_MAX["help"]:
            log.warning("tickets: the help of type '%s' is longer than %d characters - no ticket "
                        "type is offered.", identifier, TYPE_FIELD_MAX["help"])
            return []
        if identifier in seen:
            log.warning("tickets: type id '%s' is declared twice - no ticket type is offered.",
                        identifier)
            return []
        seen.add(identifier)
        # THE DECLARATION IS READ AS A BOOLEAN AND NOTHING ELSE: an absent key is False, and a value
        # that is not exactly ``true`` is False too — YAML answers a bare ``yes`` as a string, and a
        # string must never silently switch a type on. Only this key is read; any OTHER key of an
        # entry is left alone here and refused by the config SCHEMA, which knows every key it allows.
        declared = entry.get("banned_only")
        if declared is not None and not isinstance(declared, bool):
            log.warning("tickets: banned_only of type '%s' is not true or false - it is read as "
                        "false.", identifier)
        found.append(TicketType(id=identifier, label=label, help=help_text,
                                banned_only=declared is True))
    return found


def resolve(config: Mapping[str, Any] | None) -> list[TicketType]:
    """The ticket types of ONE plugin config (its ``DEFAULT`` block), validated once.

    A config that states no ``types`` key answers the SHIPPED list; a config that states an unusable
    one answers ``[]`` and logs why. Never raises: a caller renders an empty picker, and
    ``open_ticket`` refuses a type that is not in the answer.
    """
    stated = config.get("types") if isinstance(config, Mapping) else None
    if stated is None:
        return _validated([dict(entry) for entry in DEFAULT_TYPES], "the shipped type list")
    return _validated(stated, "types")


def from_dicts(entries: Any) -> list[TicketType]:
    """The ``ticket_types`` answer's ``types`` dicts back as typed entries — unusable ones are ``[]``.

    A surface that asked the ACTION for the caller's own list must be able to hand that answer to this
    module without re-reading a config it does not own: the answer is already validated and already
    filtered, so this only re-states its four fields.
    """
    found: list[TicketType] = []
    for entry in entries or ():
        if not isinstance(entry, Mapping) or not _text(entry.get("id")):
            continue
        found.append(TicketType(id=_text(entry.get("id")), label=_text(entry.get("label")),
                                help=_text(entry.get("help")),
                                banned_only=entry.get("banned_only") is True))
    return found


def ids(types: list[TicketType]) -> set[str]:
    """The ids of *types* — what ``open_ticket`` accepts and the panel's picker offers."""
    return {entry.id for entry in types}


def is_banned_only(types: list[TicketType], identifier: str) -> bool:
    """Whether *identifier* is a type of *types* that DECLARES it is for a banned player only."""
    return any(entry.id == identifier and entry.banned_only for entry in types)


def without_banned_only(types: list[TicketType]) -> list[TicketType]:
    """*types* minus the ones that declare they are for a banned player only."""
    return [entry for entry in types if not entry.banned_only]


def limits(config: Mapping[str, Any] | None) -> dict[str, int]:
    """The HTTP-safe length bounds of a subject and a body, completed from the shipped defaults.

    A stated value outside :data:`~.const.LIMIT_RANGE` is refused with a WARNING and the shipped
    bound applies: a limit nobody can type into would make the form unusable, and an unbounded one
    would let a crafted body grow the table.
    """
    stated = config.get("limits") if isinstance(config, Mapping) else None
    bounds = dict(DEFAULT_LIMITS)
    if not isinstance(stated, Mapping):
        return bounds
    for field, (low, high) in LIMIT_RANGE.items():
        value = stated.get(field)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            log.warning("tickets: limits.%s must be a whole number between %d and %d - the shipped "
                        "bound of %d applies.", field, low, high, DEFAULT_LIMITS[field])
            continue
        bounds[field] = value
    return bounds


def plugin_config() -> dict:
    """The running cog's ``DEFAULT`` config block, or ``{}`` when this process runs no plugin."""
    return gate.plugin_config(gate.running_cog())
