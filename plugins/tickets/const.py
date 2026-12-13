"""The ticket desk's fixed vocabulary: shipped defaults, bounds and the one staff-role list.

These values are the CODE HOME of the plugin's configuration (the schema is the second home and the
generated catalogs the third). A ``tickets.yaml`` may override the type list, the length limits, the
retention and the Discord block; anything it does not state stays as it is written here, so the
plugin boots with no config file at all.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

log = logging.getLogger(__name__)

#: The roles that may close a ticket, read a hidden note and open the console inbox. A plugin may
#: not import the console package, so the names are stated here ONCE and the console capability
#: declaration re-uses the same two.
STAFF_ROLES: tuple[str, ...] = ("Admin", "DCS Admin")

#: The shipped type list — what ``/ticket`` and the website offer when the config names none.
#:
#: ``banned_only`` marks a type that only makes sense for a player who IS banned: it is offered to a
#: reporter whose linked player holds an active ban, and to every reporter the desk cannot tell about
#: (no linked player, no staff caller). The ``ban`` id is FROZEN: ticket rows already store it, so a
#: rename would orphan every appeal ever filed.
DEFAULT_TYPES: tuple[dict[str, object], ...] = (
    {"id": "bug", "label": "Bug report", "help": "Something is broken or behaves wrong."},
    {"id": "ban", "label": "Unban request",
     "help": "Please attach the ban reason and the date.", "banned_only": True},
    {"id": "other", "label": "Other",
     "help": "An account problem, a question, or anything that is not one of the two above."},
)

#: The shipped bounds of a ticket's two free-text fields, in characters.
DEFAULT_LIMITS: dict[str, int] = {"subject": 120, "body": 4000}

#: What each bounded field is allowed to hold: a subject is a headline, a body is a conversation.
LIMIT_RANGE: dict[str, tuple[int, int]] = {"subject": (10, 400), "body": (100, 20000)}

#: Bounds of the type list's own fields, checked by :func:`plugins.tickets.types.resolve`.
TYPE_FIELD_MAX: dict[str, int] = {"id": 40, "label": 80, "help": 300}

#: Closed tickets are kept for ever unless the operator says otherwise (days; 0 = no pruning).
RETENTION_DEFAULT = 0

#: The bounds of ``retention_days``, in days: a whole number of days, and 0 for "nothing is purged".
RETENTION_RANGE: tuple[int, int] = (0, 3650)

#: The ``auto_close`` config block, complete: a ticket the desk has not heard about for
#: ``after_days`` closes itself, and ``warn_days`` before that the thread is told once. Off unless
#: ``enabled`` is exactly true — the desk closes other people's tickets only when it is asked to.
AUTO_CLOSE_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "after_days": 7,
    "warn_days": 2,
}

#: The bounds of the two auto-close day counts, checked by :func:`auto_close_settings`.
AUTO_CLOSE_RANGE: dict[str, tuple[int, int]] = {"after_days": (1, 3650), "warn_days": (0, 3650)}

#: The ``closed_by`` of a ticket the desk closed itself, and the ``author_key`` of the ONE warning
#: it writes in a thread first. Deliberately not a person's name: a surface translates this value,
#: and a made-up member name would read as somebody having pressed Close.
AUTO_CLOSE_KEY = "auto:silence"

#: How many tickets ONE sweep phase handles — warnings, closes and purges each take at most this
#: many. A backlog is worked off by the following ticks instead of becoming one long transaction.
SWEEP_BATCH = 50

#: Hours between two sweeps. A silence is measured in days; an hour is the resolution the desk
#: promises to notice one in, which is what keeps a ``warn_days: 2`` warning two days ahead.
SWEEP_INTERVAL_HOURS = 1.0

#: The ``discord`` config block, complete: the plugin's Discord half is off unless it is switched on.
DISCORD_DEFAULTS: dict[str, object] = {
    "enabled": False,
    "panel_channel": -1,
    "category": -1,
    "access_roles": ["Admin", "DCS Admin"],
    "ping": "",
}

#: The state machine, in order: filed, taken by a staff member, done. ``accepted`` is stamped by the
#: first staff message in the ticket's scope, never by a hand — see
#: :func:`plugins.tickets.writes.add_message`.
STATUS_OPEN = "open"
STATUS_ACCEPTED = "accepted"
STATUS_CLOSED = "closed"
STATUSES: tuple[str, ...] = (STATUS_OPEN, STATUS_ACCEPTED, STATUS_CLOSED)

#: The ``attachments`` config block, complete: the store ships switched on, with its own bounds.
ATTACH_DEFAULTS: dict[str, object] = {
    "dir": "config/tickets/attachments",
    "max_file_mb": 25,
    "max_files": 10,
}

#: The bounds of the two numeric attachment settings, checked by
#: :func:`plugins.tickets.files.settings`.
ATTACH_RANGE: dict[str, tuple[int, int]] = {"max_file_mb": (1, 100), "max_files": (1, 50)}

#: The ONLY suffixes a ticket accepts. A closed list rather than a deny-list: everything not named
#: here is refused, so a new dangerous format is refused by default instead of admitted by accident.
ATTACH_SUFFIXES: tuple[str, ...] = (".acmi", ".zip", ".png", ".jpg", ".jpeg", ".webp", ".txt",
                                    ".log")

#: Which surface wrote a message row.
SOURCE_WEB = "web"
SOURCE_CONSOLE = "console"
SOURCE_DISCORD = "discord"
SOURCES: tuple[str, ...] = (SOURCE_WEB, SOURCE_CONSOLE, SOURCE_DISCORD)

#: Who wrote it, as the thread renders it.
AUTHOR_REPORTER = "reporter"
AUTHOR_STAFF = "staff"
AUTHOR_SYSTEM = "system"
AUTHOR_KINDS: tuple[str, ...] = (AUTHOR_REPORTER, AUTHOR_STAFF, AUTHOR_SYSTEM)

#: The one identity backend that also carries a Discord snowflake.
BACKEND_DISCORD = "discord"

#: How many tickets one read returns when the caller names no limit.
DEFAULT_PAGE = 50
MAX_PAGE = 200


def _whole_days(raw: Any, *, field: str, default: int, bounds: tuple[int, int]) -> int:
    """*raw* as a whole number of days inside *bounds*, or *default* with one WARNING.

    A value that is not a whole number — a string a hand-edited file kept as text, a float, a bool —
    and a value outside the bounds both fall back to the shipped default rather than being coerced:
    a sweep must never close or purge a ticket on a number nobody can read back.
    """
    low, high = bounds
    value: int | None = None
    if not isinstance(raw, bool):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = None
    if value is None:
        log.warning("tickets: %s is not a whole number of days (%r) - %d applies.",
                    field, raw, default)
        return default
    if not low <= value <= high:
        log.warning("tickets: %s must be between %d and %d days (%r) - %d applies.",
                    field, low, high, raw, default)
        return default
    return value


def auto_close_settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """The ``auto_close`` block of ONE plugin config, completed from the shipped defaults.

    ``enabled`` is read as the BOOLEAN true and nothing else: a string ``"yes"``, a ``1`` and a
    missing key all mean the desk does not close other people's tickets. The two day counts are
    read through :data:`AUTO_CLOSE_RANGE`, and a block that is not a mapping is the shipped default
    block, so a malformed file closes nothing.
    """
    block: dict[str, Any] = dict(AUTO_CLOSE_DEFAULTS)
    stated = config.get("auto_close") if isinstance(config, Mapping) else None
    if not isinstance(stated, Mapping):
        return block
    block["enabled"] = stated.get("enabled") is True
    for field in ("after_days", "warn_days"):
        value = stated.get(field)
        if value is None:
            continue
        block[field] = _whole_days(value, field=f"auto_close.{field}",
                                   default=int(AUTO_CLOSE_DEFAULTS[field]),
                                   bounds=AUTO_CLOSE_RANGE[field])
    return block


def retention_days(config: Mapping[str, Any] | None) -> int:
    """``retention_days`` of ONE plugin config, or :data:`RETENTION_DEFAULT` (0 = keep for ever).

    A negative, unreadable or out-of-range value answers the default and says so: 0 deletes nothing,
    which is the state every install has until an operator states a window.
    """
    stated = config.get("retention_days") if isinstance(config, Mapping) else None
    if stated is None:
        return RETENTION_DEFAULT
    return _whole_days(stated, field="retention_days", default=RETENTION_DEFAULT,
                       bounds=RETENTION_RANGE)

