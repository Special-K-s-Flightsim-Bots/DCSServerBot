"""THE ONE-SHOT NOTICE's shape — the dict ``templates/_notice.html`` renders, built in ONE place.

A notice is the outcome of the write that just ran, stored in the session and popped by the page the
redirect lands on (``pages/actions.pop_notice``). Every writer of one goes through :func:`build_notice`
/ :func:`store_notice` here, so the keys the template reads as ATTRIBUTES (``notice.refusal``,
``notice.audit_warning``) cannot be omitted by one page's hand-built copy: Jinja runs with
StrictUndefined, so a notice missing a key the template reads answers 500 on whichever page pops it —
the message outlives the page that wrote it.

The MESSAGE is BOUNDED here, at the point it enters the session rather than at each render: the value
rides in the SignedCookie session, so its size is the cookie's size. The clip is the console's own
visible truncation marker (``core.actions.bound_text``), so a clipped refusal does not read as a whole
one.

``refusal`` says the message is the CONSOLE's own wording (translatable chrome, looked up through
``_`` at render) rather than an action's runtime message (composed where the action runs, shown on
Discord too, rendered verbatim).
"""
from __future__ import annotations

from typing import Any

from core.actions import AUDIT_NOT_RECORDED, bound_text

__all__ = ["NOTICE_KEY", "NOTICE_MAX_CHARS", "build_notice", "store_notice"]

#: Where the pending notice lives in the session.
NOTICE_KEY = "_action_notice"

#: The most characters a notice message may occupy in the session cookie.
NOTICE_MAX_CHARS = 300

#: The keys a notice's "Apply now" control needs to render a form that posts somewhere: the template
#: reads each one, so a payload missing any of them would answer 500 rather than show no control.
APPLY_KEYS = frozenset({"action", "csrf_field", "csrf_token", "kind_field", "kind",
                        "name_field", "name", "label"})


def build_notice(message: Any, *, ok: bool, audit: str = "", refusal: bool = False,
                 action: str = "", revert: str = "", revert_omitted: str = "",
                 applies: str = "", apply: dict | None = None, pending: bool = False,
                 reload: str = "") -> dict:
    """The notice's full shape for one write's outcome.

    Every key ``_notice.html`` and ``base.html`` read is present on EVERY notice, whether or not this
    write fills it: ``message`` (bounded), ``ok``, ``audit``, ``audit_warning`` (an audit that could
    not be recorded is rendered, never a green banner over a lost trail), ``refusal``, ``action``,
    ``revert``/``revert_omitted`` (the one-shot Revert and the visible reason it could not be
    offered), ``apply`` (the "Apply now" control's data, or ``None`` for nothing to apply),
    ``pending``/``reload`` (the started apply's self-reload and its manual link), and ``applies``
    (when the saved file takes effect).
    """
    return {
        "message": bound_text(message, NOTICE_MAX_CHARS),
        "ok": bool(ok),
        "audit": audit,
        "audit_warning": audit == AUDIT_NOT_RECORDED,
        "refusal": bool(refusal),
        "action": action,
        "revert": revert,
        "revert_omitted": revert_omitted,
        "applies": applies,
        "apply": apply,
        "pending": bool(pending),
        "reload": reload,
    }


def store_notice(request, message: Any, **fields) -> bool:
    """Build the notice for *message* and store it as the session's pending one.

    ``False`` when the request carries no session (a request served without SessionMiddleware has
    nowhere to put a notice) — the caller's write stands, it simply has nothing to report.
    """
    try:
        request.session[NOTICE_KEY] = build_notice(message, **fields)
    except (AssertionError, KeyError):                 # pragma: no cover - no session on this request
        return False
    return True
