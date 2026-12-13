"""Who may read, reply to and close a ticket — the ONE scope and staff decision.

A ticket's audience is its ``scope_token`` — the ``managed_by`` VALUE the ticket was filed under, or
``NULL`` for the untagged bucket. The rule itself is not restated here: this module applies
``Scope.allows`` (``core.utils.discord.holds_scope`` behind it) to that one value, so a ticket and a
server are decided by the same comparison.

Which scope a request carries is the SURFACE's fact, not this module's: the console hands in the
caller's scope, a public site hands in the caller's IDENTITY alone (its own ``group_role`` binding
travels as ``site_scope`` and is never staff, see :func:`is_manager`), and a Discord interaction the
member's roles. It arrives on the action's context (``ctx._scope``) and never as a parameter, because
a parameter becomes a REST/MCP field a caller could set.

Three answers, and they are deliberately different:

* :func:`authorize` — reporter-or-staff for a read/reply, staff-only when the caller asks for a
  staff-only act. Its refusal is the SAME sentence a nonexistent id gets, so a manager cannot
  enumerate another scope's queue by probing ids.
* :func:`visible_tokens` — the subset of the tokens PRESENT in the table that this caller's scope
  accepts, which is what the inbox's ``scope_token = ANY(...)`` filter is built from. ONE rule, so a
  list and a detail view cannot disagree about which tickets exist.
* :func:`is_staff` — the roles-or-manager fact both of the above hang off.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from core import get_translation
from core.utils.discord import holds_scope

from .const import BACKEND_DISCORD, STAFF_ROLES

log = logging.getLogger(__name__)
_ = get_translation(__name__.split('.')[1])

#: What a caller learns when a ticket is not theirs, and also when it does not exist. One sentence.
TICKET_NOT_FOUND = _("Ticket not found.")


@dataclass(frozen=True, slots=True)
class SiteScope:
    """The queue a SURFACE serves — a site's ``group_role`` binding, never a caller's own reach.

    Duck-compatible with the console's ``Scope`` wherever the seam reads one (``allows``, ``tokens``,
    ``resolved``, ``unrestricted``, ``declared``, ``cluster_default``), so it filters a list and a
    transcript exactly as ``Scope.restricted((token,))`` does. The one difference is
    ``page_derived``: it states whose QUEUE this is, and :func:`is_manager` refuses it.
    """

    token: str
    page_derived: bool = True
    resolved: bool = True
    unrestricted: bool = False
    declared: bool = False
    cluster_default: bool = False

    @property
    def tokens(self) -> frozenset:
        """The single binding, as the token set the scope comparison reads."""
        return frozenset({self.token})

    def allows(self, managed_by: Any) -> bool:
        """Whether a thing declaring *managed_by* belongs to this site's queue.

        The untagged bucket (an empty ``managed_by``) does NOT: a binding is an allow-list of one
        value, the same fail-closed rule a manager's scope applies.
        """
        if not self.resolved:
            return False
        values = tuple(managed_by or ())
        if not values:
            return False
        try:
            return bool(holds_scope(values, self.tokens))
        except Exception:
            log.exception("the site binding could not be applied - refusing")
            return False


def site_scope(token: Any) -> SiteScope:
    """The scope a surface builds from ONE site's ``group_role`` — its queue, not its visitor's reach."""
    return SiteScope(token=str(token or "").strip())


def page_derived(scope: Any | None) -> bool:
    """Whether *scope* describes a PAGE's binding rather than the caller's own reach."""
    return scope is not None and bool(getattr(scope, "page_derived", False))


def scope_of(ctx: Any) -> Any | None:
    """The caller's scope value, or ``None``. Read off the context, never off a parameter.

    ``_scope`` is the declared carrier on ``core.actions.ActionContext`` (duck-typed there, because
    ``core`` may not import the console's ``Scope``). A context that carries none — a REST or MCP
    caller — has no scope, which denies.
    """
    return getattr(ctx, "_scope", None)


def scope_allows(scope: Any | None, managed_by: Iterable[Any]) -> bool:
    """Whether *scope* holds a thing declaring *managed_by*. A missing or raising scope denies."""
    if scope is None:
        return False
    allows = getattr(scope, "allows", None)
    if not callable(allows):
        return False
    try:
        return bool(allows(tuple(managed_by or ())))
    except Exception:
        log.exception("the caller's scope could not be applied - refusing")
        return False


def scope_unrestricted(scope: Any | None) -> bool:
    """Whether *scope* sees everything (``Admin``, break-glass) — the one flag that skips filtering."""
    return scope is not None and bool(getattr(scope, "unrestricted", False))


def is_manager(ctx: Any) -> bool:
    """Whether this caller is a MANAGER of at least one queue.

    ``ctx.manages_only`` alone is NOT the answer: it is true for EVERY restricted scope, so the plain
    flag would make any restricted holder a manager. A manager is the CONSOLE's notion: a restricted
    scope whose tokens actually match a server's ``managed_by`` value
    (``services.webservice.scope.manages_any_server``), which is why the live fleet is read here.

    THE CONTRACT: staff authority is the PERSON's, never the PAGE's — a scope resolved from the
    caller's own access grants answers here, while a surface's binding built with :func:`site_scope`
    (``page_derived``) never does, whatever queue it names.

    Fails closed: no scope, a page-derived scope, a scope that raises, and an unreadable fleet each
    answer ``False``.
    """
    if not bool(getattr(ctx, "manages_only", False)):
        return False
    scope = scope_of(ctx)
    if page_derived(scope):
        return False
    tokens = known_scope_tokens()
    if tokens is None:
        return False
    return any(scope_allows(scope, (token,)) for token in tokens)


def is_staff(ctx: Any) -> bool:
    """Whether this caller may act as staff: a staff ROLE, or a manager of a queue.

    Roles first (the console's capability vocabulary), then :func:`is_manager`. A context carrying
    neither fails closed.
    """
    if set(getattr(ctx, "roles", None) or ()) & set(STAFF_ROLES):
        return True
    return is_manager(ctx)


def scope_token_of(ticket: Mapping[str, Any] | None) -> str | None:
    """A ticket row's ``scope_token``, as the scope comparison wants it (``None`` = untagged)."""
    if not isinstance(ticket, Mapping):
        return None
    value = ticket.get("scope_token")
    return str(value) if value else None


def staff_in_scope(ctx: Any, ticket: Mapping[str, Any] | None) -> bool:
    """Whether this caller is staff AND the ticket is inside their scope."""
    if not is_staff(ctx):
        return False
    token = scope_token_of(ticket)
    return scope_allows(scope_of(ctx), (token,) if token else ())


def identity_key(ctx: Any) -> str:
    """This caller's ``<backend>:<subject>`` identity, or ``""`` when the context states none.

    The console's ``from_web`` stamps the backend and the subject on the context (they build the
    audit's ``[web:backend/subject]`` token), and the SAME stamp is written onto a ticket as
    ``reporter_key`` — so a reporter is recognised whatever surface they return on. Both sides go
    through one sanitiser (``core.actions._audit_token``), which is what keeps the comparison honest.
    """
    backend = str(getattr(ctx, "_audit_backend", "") or "")
    subject = str(getattr(ctx, "_audit_subject", "") or "")
    if not backend or not subject:
        return ""
    return f"{backend}:{subject}"


def reporter_discord_id(ctx: Any) -> int | None:
    """The caller's Discord snowflake, when its backend IS Discord. Never raises."""
    if str(getattr(ctx, "_audit_backend", "") or "") != BACKEND_DISCORD:
        return None
    try:
        return int(str(getattr(ctx, "_audit_subject", "") or ""))
    except (TypeError, ValueError):
        return None


def is_reporter(ctx: Any, ticket: Mapping[str, Any] | None) -> bool:
    """Whether this caller filed *ticket* — an identity match, never a name match."""
    if not isinstance(ticket, Mapping):
        return False
    mine = identity_key(ctx)
    return bool(mine) and mine == str(ticket.get("reporter_key") or "")


def authorize(ctx: Any, ticket: Mapping[str, Any] | None, *, staff: bool = False) -> str | None:
    """The refusal *ctx* earns for acting on *ticket*, or ``None`` when it may.

    ``staff=True`` asks for an act only staff-in-scope may perform (a hidden note, a close): the
    reporter's own ticket does NOT qualify. ``staff=False`` admits the reporter as well — a read, or
    a plain reply. Both refusals use :data:`TICKET_NOT_FOUND`, the sentence a missing id earns.
    """
    if staff:
        return None if staff_in_scope(ctx, ticket) else TICKET_NOT_FOUND
    if is_reporter(ctx, ticket) or staff_in_scope(ctx, ticket):
        return None
    return TICKET_NOT_FOUND


def visible_tokens(scope: Any | None, present: Iterable[str | None]) -> frozenset[str | None]:
    """The tokens among *present* that *scope* accepts — the inbox filter, computed once.

    The untagged bucket is ``None`` and is asked as an empty ``managed_by``: a cluster scope keeps it,
    a manager's scope does not. A scope that cannot be resolved accepts nothing, so the answer is
    empty rather than everything.
    """
    allowed: set[str | None] = set()
    for token in present:
        if scope_allows(scope, (token,) if token else ()):
            allowed.add(token)
    return frozenset(allowed)


def known_scope_tokens() -> set[str] | None:
    """Every ``managed_by`` value the live fleet declares, or ``None`` when the fleet is unreadable.

    Read from the PROCESS's own ``ServiceBus``, never from ``ctx.bus``: a web caller's bus is the
    console's caller-scoped cluster, so it would refuse a reporter's own site. The fleet is what the
    installation runs, which is an installation fact rather than a permission.
    """
    try:
        from core.services.registry import ServiceRegistry
        from services.servicebus import ServiceBus

        bus = ServiceRegistry.get(ServiceBus)
    except Exception:
        log.debug("the service bus could not be resolved in this process")
        return None
    servers = getattr(bus, "servers", None)
    if not isinstance(servers, Mapping):
        return None
    tokens: set[str] = set()
    for server in servers.values():
        locals_ = getattr(server, "locals", None)
        if not isinstance(locals_, Mapping):
            continue
        for value in locals_.get("managed_by") or ():
            text = str(value or "").strip()
            if text:
                tokens.add(text)
    return tokens
