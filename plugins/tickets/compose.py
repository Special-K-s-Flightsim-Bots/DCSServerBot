"""The ticket desk's ONE body composition — the words every door puts around the reporter's text.

WHAT THIS ANSWERS. A ticket's opening message is the reporter's own words followed by a short
summary: the in-game name, when it happened, and the server when one was picked. Both doors — the
Discord modal and the public site's form — compose it through :func:`compose_body`, so the two cannot
word or order it differently and a change to the summary reaches both at once.

WHY IT IS NOT IN ``views``. ``views`` is the Discord surface and imports discord.py; the site page has
to compose the same words without importing a bot surface. This module imports the translation helper
and nothing else, so either surface may use it.

THE CAP. The summary is appended AFTER the reporter's text and the desk measures the COMPOSED message
against ``limits.body``. :func:`body_cap` is therefore the most a body input may accept — the
configured limit minus the room the summary can take — so a form never accepts words the write would
then refuse.
"""
from __future__ import annotations

from typing import Iterable

from core import get_translation

_ = get_translation(__name__.split('.')[1])

SUMMARY_NAME = _("In-game name: {}")
SUMMARY_WHEN = _("When: {}")
SUMMARY_SERVER = _("Server: {}")

#: The most the two typed fields can hold, as the ticket form bounds them. The cap below is measured
#: against these, so it holds for any input the form accepts.
NAME_MAX = 80
WHEN_MAX = 120

#: What separates the reporter's text from the summary.
SEPARATOR = "\n\n"


def summary_block(in_game_name: str, when: str, server: str) -> str:
    """The short summary the opening message closes with: one line per fact, the server last.

    A line is composed only when its value is: an unanswered question leaves no dangling label and no
    trailing separator behind.
    """
    values = (str(in_game_name or "").strip(), str(when or "").strip())
    lines = [template.format(value) for template, value
             in zip((SUMMARY_NAME, SUMMARY_WHEN), values) if value]
    if server:
        lines.append(SUMMARY_SERVER.format(str(server)))
    return "\n".join(lines)


def compose_body(what_happened: str, in_game_name: str, when: str, server: str) -> str:
    """The opening message: the reporter's words, then the summary."""
    parts = [str(what_happened or "").strip(), summary_block(in_game_name, when, server)]
    return SEPARATOR.join(part for part in parts if part)


def _widest(template: str, width: int) -> int:
    """The characters one summary line takes for a value of *width*, in the current language."""
    return len(template.format("x" * width)) if "{}" in template else len(template)


def summary_room(*, name_max: int = NAME_MAX, when_max: int = WHEN_MAX, server_max: int = 0) -> int:
    """The most characters :func:`compose_body` can add to a body of at most those field widths."""
    room = _widest(SUMMARY_NAME, name_max) + 1 + _widest(SUMMARY_WHEN, when_max)
    if server_max:
        room += 1 + _widest(SUMMARY_SERVER, server_max)
    return room + len(SEPARATOR)


def body_cap(body_limit: int, *, name_max: int = NAME_MAX, when_max: int = WHEN_MAX,
             server_max: int = 0) -> int:
    """The most a body may carry so the COMPOSED message still fits *body_limit*."""
    return max(1, int(body_limit) - summary_room(name_max=name_max, when_max=when_max,
                                                 server_max=server_max))


def body_cap_for(body_limit: int, servers: Iterable[str] = ()) -> int:
    """:func:`body_cap` with the room measured against the longest server name actually offered."""
    longest = max((len(str(name)) for name in servers or ()), default=0)
    return body_cap(body_limit, server_max=longest)
