"""The plugin's ONE gate: which running cog holds the config, and whether its Discord half is on.

An ``@action`` receives only its ``ctx``, so the plugin's own configuration — the type list, the
length limits, the ``discord`` block — is read from the RUNNING cog. That is the punishment
precedent's shape (``plugins/punishment/actions.py::_publish``): the cog is resolved out of the
service registry, and an absent cog is a legitimate answer rather than an error, because a process
without plugins (an agent node, a headless one) has none.

:func:`discord_bridge` answers ``None`` for BOTH "the cog is not there" and "the key is false", and
``None`` means OFF: no channel is opened, no ping is sent, no panel is ensured. A driver that stands
down only on an exact ``False`` runs its work whenever the answer is ``None``, which is the trap this
module exists to avoid.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .const import DISCORD_DEFAULTS

log = logging.getLogger(__name__)

#: How long one direct message may take before it is given up on, in seconds. A DM that cannot be
#: delivered is a WARNING, never a write that hangs on Discord.
DM_TIMEOUT = 10.0

#: The site page id a ticket desk is served under: a site's menu entry is the switch
#: (``services.webservice.sites.Site.page_enabled``).
TICKETS_PAGE = "tickets"


def running_bot() -> Any | None:
    """This process's running bot, or ``None``. Never raises.

    Resolved out of the service registry, which is the same door :func:`running_cog` opens: a
    process with no bot (an agent node, a service without a client) answers ``None``.
    """
    try:
        from core.services.registry import ServiceRegistry
        from services.bot.service import BotService

        return getattr(ServiceRegistry.get(BotService), "bot", None)
    except Exception:
        log.debug("the running bot could not be resolved - no ticket cog in this process")
        return None


def running_cog() -> Any | None:
    """This process's running Tickets cog, or ``None``. Never raises.

    ``None`` is the ordinary answer in a process that loads no plugins — an agent node, a service
    without a bot. Every reader below treats it as "nothing configured", never as a failure.
    """
    bot = running_bot()
    if bot is None:
        return None
    getter = getattr(bot, "get_cog", None)
    cog = getter("Tickets") if callable(getter) else None
    if cog is None:
        cog = (getattr(bot, "cogs", None) or {}).get("Tickets")
    return cog


def plugin_config(cog: Any | None) -> dict:
    """The ``DEFAULT`` block of the plugin's config — what ``get_config(None)`` answers.

    ``{}`` when there is no cog and when the cog carries no config at all: the caller then reads the
    shipped defaults, which is exactly what a fresh install with no ``tickets.yaml`` must do.
    """
    if cog is None:
        return {}
    getter = getattr(cog, "get_config", None)
    if not callable(getter):
        return {}
    try:
        config = getter(None)
    except Exception:
        log.exception("the ticket configuration could not be read - the shipped defaults apply")
        return {}
    return dict(config) if isinstance(config, dict) else {}


def discord_config(config: dict | None) -> dict:
    """The ``discord`` block of *config*, completed from the shipped defaults."""
    block = (config or {}).get("discord")
    merged = dict(DISCORD_DEFAULTS)
    if isinstance(block, dict):
        merged.update(block)
    return merged


def discord_bridge(cog: Any | None = None) -> Any | None:
    """The Discord half of this plugin, or ``None`` when it is switched off.

    Resolved through the RUNNING cog: ``None`` covers both an absent cog and a ``discord.enabled``
    that is anything other than ``True``, and ``None`` is "off" — never "try anyway". The answer is
    the cog itself when the half is on, because the channel, the panel and the ping are the cog's
    own behaviour; every call site reaches its methods tolerantly (:func:`bridge_method`).
    """
    resolved = running_cog() if cog is None else cog
    if resolved is None:
        return None
    if discord_config(plugin_config(resolved)).get("enabled") is not True:
        return None
    return resolved


def fleet_servers() -> list[dict[str, Any]]:
    """The live fleet as the panel's server picker offers it: ``[{"name", "managed_by"}]``.

    Read from the PROCESS's own ``ServiceBus`` — the same source
    :func:`plugins.tickets.policy.known_scope_tokens` validates a queue against — because a Discord
    interaction carries no caller-scoped cluster. Sorted by name so the picker's order is stable, and
    an unreadable fleet answers an empty list rather than raising on a render.
    """
    try:
        from core.services.registry import ServiceRegistry
        from services.servicebus import ServiceBus

        bus = ServiceRegistry.get(ServiceBus)
    except Exception:
        log.debug("the service bus could not be resolved in this process - no server to offer")
        return []
    servers = getattr(bus, "servers", None)
    if not isinstance(servers, dict):
        return []
    found: list[dict[str, Any]] = []
    for name, server in servers.items():
        local = getattr(server, "locals", None)
        declared = local.get("managed_by") if hasattr(local, "get") else None
        managed_by = tuple(str(value).strip() for value in declared or () if str(value).strip())
        found.append({"name": str(name), "managed_by": managed_by})
    return sorted(found, key=lambda entry: entry["name"])


# ---------------------------------------------------- the site and its public address (the readers)


def config_dir_of(node: Any) -> str:
    """The configuration directory *node* carries, or ``""`` when it carries none."""
    value = getattr(node, "config_dir", None)
    return str(value) if value else ""


def _site_module() -> Any | None:
    """The console's site-catalogue module, or ``None`` when this process has no console package."""
    try:
        from services.webservice import sites

        return sites
    except Exception:
        log.debug("tickets: the site catalogue reader could not be imported", exc_info=True)
        return None


def site_block(node: Any) -> Mapping | None:
    """The installation's ``sites:`` block, or ``None`` when no catalogue is readable.

    Read through the console's own loader (``sites.load_site_block``), so a key accepted here is a key
    a site page is served under and there is no second spelling of "a site exists". *node* is read
    for its ``config_dir`` only: this module loads in every process the bot starts, an agent node
    without a console included, so the console package is imported inside the function.
    """
    sites = _site_module()
    config_dir = config_dir_of(node)
    if sites is None or not config_dir:
        return None
    try:
        block = sites.load_site_block(config_dir)
    except Exception:
        log.debug("tickets: the site block could not be read", exc_info=True)
        return None
    return block if isinstance(block, Mapping) else None


def root_site_key() -> str:
    """The block key of the site served at the site root (``sites.ROOT_KEY``)."""
    return str(getattr(_site_module(), "ROOT_KEY", "root"))


def site_prefix(block: Mapping | None, site_key: Any) -> str | None:
    """The URL prefix *site_key* is served under, or ``None`` when the block does not serve it.

    The catalogue's own rule (``sites.Site.prefix``): the root key is served at ``""`` and every
    other site at ``/<slug>``, a block naming no ``slug`` being served under its KEY. A site whose
    ``enabled`` is false registers no route, so it answers nothing at all.
    """
    key = str(site_key or "").strip()
    if not key or not isinstance(block, Mapping) or key not in block:
        return None
    entry = block.get(key)
    if isinstance(entry, Mapping) and entry.get("enabled") is False:
        return None
    if key == root_site_key():
        return ""
    slug = str(entry.get("slug") or "").strip() if isinstance(entry, Mapping) else ""
    return f"/{slug or key}"


def desk_serves(block: Mapping | None, site_key: Any) -> bool:
    """Whether *site_key* is ENABLED and its menu links the ticket desk.

    ``nav`` is the only switch a site page has (``sites.Site.page_enabled``), and the tickets page is
    one of the ids a site is not born with: a block that names no ``nav`` offers the shipped default,
    which does not carry it.
    """
    key = str(site_key or "").strip()
    if not key or not isinstance(block, Mapping):
        return False
    entry = block.get(key)
    if not isinstance(entry, Mapping) or entry.get("enabled") is False:
        return False
    declared = entry.get("nav")
    ids = [str(item).strip() for item in declared] if isinstance(declared, (list, tuple)) \
        else [str(item) for item in getattr(_site_module(), "DEFAULT_NAV", ())]
    return TICKETS_PAGE in ids


def desk_sites(node: Any) -> list[str]:
    """The keys of the sites that serve the ticket desk, in catalogue order."""
    block = site_block(node)
    if block is None:
        return []
    return [str(key) for key in block if desk_serves(block, key)]


def public_origin(node: Any) -> str:
    """The installation's OWN public origin — ``auth.public_base_url`` of the web service.

    A site block carries its address PATH (its slug) and no host, so the host is read from the
    installation's own configuration and never from a constant or a request header. ``""`` when
    nothing is configured.
    """
    config_dir = config_dir_of(node)
    if not config_dir:
        return ""
    try:
        from core.utils.yaml_helper import new_yaml

        path = Path(config_dir) / "services" / "webservice.yaml"
        if not path.is_file():
            return ""
        document = new_yaml().load(path.read_text(encoding="utf-8")) or {}
        block = document.get("DEFAULT") if isinstance(document, Mapping) else None
        auth = block.get("auth") if isinstance(block, Mapping) else None
        origin = auth.get("public_base_url") if isinstance(auth, Mapping) else None
    except Exception:
        log.debug("tickets: the installation's public origin could not be read", exc_info=True)
        return ""
    return str(origin or "").strip().rstrip("/")


def site_for_scope(node: Any, scope_token: Any) -> str | None:
    """The URL prefix of the site serving *scope_token*'s ticket desk, or ``None``.

    The picker, in order: the site whose ``group_role`` IS the ticket's queue, the root site when it
    serves the desk, the only site that does. More than one candidate and no scope match is an
    AMBIGUITY — one WARNING and no prefix, never a guess: a link into another community's site shows
    the reporter a desk that is not theirs.
    """
    block = site_block(node)
    candidates = [str(key) for key in (block or {}) if desk_serves(block, key)]
    if not candidates:
        log.warning("tickets: no site serves the ticket desk - the ticket is reported without a "
                    "link")
        return None
    token = str(scope_token or "").strip()
    if token:
        matched = [key for key in candidates
                   if str(((block or {}).get(key) or {}).get("group_role") or "").strip() == token]
        if matched:
            return site_prefix(block, matched[0])
    if root_site_key() in candidates:
        return site_prefix(block, root_site_key())
    if len(candidates) == 1:
        return site_prefix(block, candidates[0])
    log.warning("tickets: %d sites serve the ticket desk and none is scoped to '%s' - the ticket "
                "is reported without a link", len(candidates), token or "-")
    return None


def ticket_link(node: Any, scope_token: Any, ticket_id: Any) -> str | None:
    """The ticket's absolute address — origin + the site's prefix + its page — or ``None``."""
    prefix = site_for_scope(node, scope_token)
    if prefix is None:
        return None
    origin = public_origin(node)
    if not origin:
        log.warning("tickets: no 'auth.public_base_url' is configured for the web service - ticket "
                    "#%s is reported without a link", int(ticket_id))
        return None
    return f"{origin}{prefix}/{TICKETS_PAGE}/{int(ticket_id)}"


def console_ticket_link(node: Any, ticket_id: Any) -> str | None:
    """The ticket's address in the CONSOLE — the public origin plus the console's ticket path.

    Staff act in the console, so the admin notice carries THIS address, not the public site page a
    reporter reads. The host is the installation's own ``auth.public_base_url`` (the reader the
    reporter's direct message also uses) and the path is
    :data:`plugins.tickets.webui.TICKET_PATH` run through ``mount.url``, so a site that owns ``/``
    moves the console to ``/console`` and this address follows it.

    ``None`` when either half cannot be built — the notice still goes, without a link. The missing
    origin is not warned about here: :func:`ticket_link`'s reader has already named it for this
    ticket.
    """
    origin = public_origin(node)
    if not origin:
        return None
    try:
        from services.webservice import mount

        from .webui import TICKET_PATH

        path = mount.url(TICKET_PATH.format(ticket_id=int(ticket_id)))
    except Exception:
        log.warning("tickets: the console address of ticket %s could not be built", ticket_id,
                    exc_info=True)
        return None
    return f"{origin}{path}"


def bridge_method(bridge: Any | None, name: str) -> Any | None:
    """The callable *name* on *bridge*, or ``None`` — so a call site tolerates a ``None`` bridge.

    ``gate.discord_bridge()`` may answer ``None`` (the shipped default) and a bridge that answers a
    ``None`` may still be a cog version that does not carry the method yet.
    """
    if bridge is None:
        return None
    method = getattr(bridge, name, None)
    return method if callable(method) else None


def snowflake(value: Any) -> int | None:
    """*value* as a Discord snowflake, or ``None`` when it is not one (a local account's subject)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def send_direct_message(discord_id: Any, text: str) -> bool:
    """Deliver ONE direct message to *discord_id*; ``True`` when Discord took it.

    Best effort by contract: closed direct messages, a member who left the guild, a bot that cannot
    see the user and Discord itself being down are ONE WARNING each and a ``False`` — never an
    exception a write would inherit, and never a wait longer than :data:`DM_TIMEOUT`.

    The recipient is resolved from the CLIENT's own user cache and then by a REST fetch, because a
    member nobody has seen this session is not in the cache. Whether Discord may be reached at all
    is the CALLER's decision (:func:`discord_bridge`); this function only delivers what it is given.
    """
    user_id = snowflake(discord_id)
    body = str(text or "").strip()
    if user_id is None or not body:
        log.debug("tickets: no Discord id or no text - no direct message is sent")
        return False
    bot = running_bot()
    if bot is None:
        log.warning("tickets: the direct message for %s could not be delivered - this process runs "
                    "no bot", user_id)
        return False
    try:
        user = bot.get_user(user_id)
        if user is None:
            fetch = getattr(bot, "fetch_user", None)
            user = await asyncio.wait_for(fetch(user_id), DM_TIMEOUT) if callable(fetch) else None
        if user is None:
            log.warning("tickets: the direct message for %s could not be delivered - Discord knows "
                        "no such user", user_id)
            return False
        await asyncio.wait_for(user.send(body[:2000]), DM_TIMEOUT)
    except Exception:
        log.warning("tickets: the direct message for %s could not be delivered", user_id,
                    exc_info=True)
        return False
    return True
