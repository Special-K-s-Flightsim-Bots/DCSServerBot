"""The User management page at ``/users`` — the local accounts and the Discord sign-in.

WHAT IT EDITS. Two blocks of ``config/services/webservice.yaml``, and nothing else::

    DEFAULT:
      auth:
        local:
          enabled: true
          users:
            - username: specialk
              password_hash: pbkdf2_sha256$…
              roles: [Admin]
              scope: [5th Guards]
        public_base_url: https://dcs.example.com
        discord:
          enabled: true
          client_id: 1184000000000000000
          client_secret_key: discord_client_secret
          auto_start: false

THE READING IS THE LOGIN'S OWN. The accounts are read through
:func:`services.webservice.auth.local.parse_users`, the role names through
:func:`services.webservice.auth.local.known_role_names`, the password is hashed with
:meth:`…local.hash_password` and bounded by ``MAX_PASSWORD_LENGTH``. There is no second parser here:
a page that read the block its own way would be a second definition of "a valid account", and the
login would eventually refuse one the page showed as fine.

THE WRITE IS THE CONFIG PRIMITIVE. Every save goes through
:func:`core.utils.configwrite.patch_config_file` with the service's own schemas, so the block is
ROUND-TRIPPED (comments, key order and ``session:``, ``dashboard:``, ``auth.breakglass`` … come out
exactly as they went in), VALIDATED by ``schemas/webservice_schema.yaml`` and written ATOMICALLY with
a ``.bak``. A hand-rolled YAML dump would drop all four.

A SAVE IS LIVE, AND THE SESSION IS NOT. After a successful write the identity layer is rebuilt
in-process (:func:`services.webservice.auth.reload_auth`), so the next request sees the new accounts
and the new role names without a bot or service restart. An account that is already signed in stays
signed in — its session carries a REFERENCE, never a role set — and its roles are re-read from the
configuration on its very next request, which is why demoting an Admin takes effect at once.

THE REFUSALS. Each one has its own sentence and none of them writes anything: a duplicate name, an
unequal password pair, an empty or too-short (or too-long) password, a role name this installation
does not define, a scope value no server declares, an account with no cluster role and no scope (it
could sign in and see nothing), and the LAST Admin being deleted or demoted.

WHAT THE DISCORD CARD DOES NOT DO. It does not write ``bot.yaml``: the console-role → Discord-role
mapping is the bot's own configuration, shared with the Discord commands, so it is SHOWN read-only
(through the in-process bot) and never edited here. And ``Test connection`` stores nothing at all —
it asks Discord's token endpoint about the id and secret that are typed on the form.
"""
from __future__ import annotations

import logging
import json
import re
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import aiohttp
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from core.utils import configwrite

from .. import i18n, mount, permissions, session
from ..auth import local as local_auth
from ..auth import discord_oauth
from ..notices import store_notice
from ..registry import NavItem
from ..scope import ADMIN_ROLE, CLUSTER_ROLES
from . import actions as actions_page
from . import access as access_page
from . import dashboard as dashboard_page

__all__ = [
    "OWNER", "USERS_PATH", "ACCOUNT_PATH", "ACCOUNT_SAVE_PATH", "ACCOUNT_DELETE_PATH",
    "DISCORD_SAVE_PATH", "DISCORD_TEST_PATH", "CAPABILITY_VIEW", "CAPABILITY_WRITE", "PAGE_ROLES",
    "TEMPLATE", "NAV_LABEL", "PAGE_TITLE", "PAGE_LEAD", "NAV_GROUP", "NAV_GROUP_LABEL", "NAV_GLYPH",
    "TAB_ACCOUNTS", "TAB_DISCORD", "QUERY_TAB", "QUERY_NAME", "MIN_PASSWORD_LENGTH",
    "FIELD_USERNAME", "FIELD_PASSWORD", "FIELD_PASSWORD_REPEAT", "FIELD_ROLES", "FIELD_SCOPE",
    "FIELD_VIEW", "FIELD_SUBJECT", "FIELD_REVISION", "FIELD_CLIENT_ID", "FIELD_CLIENT_SECRET",
    "FIELD_CLIENT_SECRET_KEY", "FIELD_BASE_URL", "FIELD_AUTO_START", "FIELD_ACTION",
    "DEFAULT_CLIENT_SECRET_KEY", "TEXT", "REFUSALS", "DISCORD_REFUSALS",
    "config_path", "service_block", "accounts", "account", "role_options", "scope_options",
    "live_scope_values", "scope_of", "validate_account", "admins", "save_account", "delete_account",
    "discord_state", "save_discord", "check_credentials", "role_map", "users_context",
    "account_context", "capabilities", "nav_items", "declare", "add_routes",
]

log = logging.getLogger(__name__)

#: the registrar owner of these paths
OWNER = "users"

USERS_PATH = "/users"
#: the account editor: ``?name=<account>`` edits it, no name adds one
ACCOUNT_PATH = "/users/account"
ACCOUNT_SAVE_PATH = "/users/account/save"
ACCOUNT_DELETE_PATH = "/users/account/delete"
DISCORD_SAVE_PATH = "/users/discord/save"
DISCORD_TEST_PATH = "/users/discord/test"

CAPABILITY_VIEW = "users.view"
CAPABILITY_WRITE = "users.write"
#: Admin only, and no scope grant: an account directory is installation-wide, and a server's manager
#: has no business reading who may sign in. Access can still hand the page to another role.
PAGE_ROLES: tuple[str, ...] = ("Admin",)

TEMPLATE = "users.html"

NAV_LABEL = i18n._("User management")
PAGE_TITLE = i18n._("User management")
PAGE_LEAD = i18n._("Who may sign in to this website, and what each account may do.")
NAV_GROUP = "Administration"
NAV_GLYPH = "users"
#: the same group as a CRUMB word (a marked msgid, translated at render)
NAV_GROUP_LABEL = i18n._("Administration")

#: the tab strip's two entries. The ACCOUNTS tab is the page's default, so a bookmark without a
#: query string lands there and ``?tab=discord`` is the only address the second one has.
TAB_ACCOUNTS = i18n._("Accounts")
TAB_DISCORD = i18n._("Discord sign-in")
QUERY_TAB = "tab"
QUERY_NAME = "name"
#: ``?tab=`` values; anything else renders the default tab (never a 404, never an empty page)
TAB_ACCOUNTS_KEY = "accounts"
TAB_DISCORD_KEY = "discord"

#: THE FLOOR THIS PAGE APPLIES. ``local.py`` owns the CEILING (``MAX_PASSWORD_LENGTH``, a
#: decompression guard on the KDF); a floor is a policy of the surface that CREATES a credential,
#: and 8 is the shortest length this console will hash for a new account.
MIN_PASSWORD_LENGTH = 8

#: the account form's field names. Read by the route and written by the template, from the same
#: constants, so a rename cannot leave the markup posting a name nobody reads.
FIELD_USERNAME = "username"
FIELD_PASSWORD = "password"
FIELD_PASSWORD_REPEAT = "password_repeat"
FIELD_ROLES = "roles"
FIELD_SCOPE = "scope"
#: which page the form was rendered on (``accounts`` or ``account``), so a refusal returns there
FIELD_VIEW = "view"
#: the account's name BEFORE the edit — what the write renames/replaces
FIELD_SUBJECT = "subject"
FIELD_REVISION = "_revision"
FIELD_CLIENT_ID = "client_id"
FIELD_CLIENT_SECRET = "client_secret"
FIELD_CLIENT_SECRET_KEY = "client_secret_key"
FIELD_BASE_URL = "public_base_url"
FIELD_AUTO_START = "auto_start"
#: the Discord form's second button: ``disable`` turns the door off without clearing the setup
FIELD_ACTION = "action"
ACTION_SAVE = "save"
ACTION_DISABLE = "disable"
#: the secret-store key an installation uses when the operator names none — the SAME default the
#: login reads (``auth.discord.client_secret_key`` falls back to it), never a second spelling.
DEFAULT_CLIENT_SECRET_KEY = discord_oauth.DEFAULT_CLIENT_SECRET_KEY

#: THE COPY. One marked msgid per sentence, rendered through the request's own ``_`` — the page
#: passes this mapping to the template as ``text`` and never composes a sentence in markup.
TEXT: dict[str, str] = {
    "local_accounts": i18n._("Local accounts"),
    "discord_card": i18n._("Discord application"),
    "accounts_tag": i18n._("%(count)s account(s)"),
    "add_account": i18n._("Add account"),
    "accounts_lead": i18n._(
        "An account holding a cluster role sees every server. An account with only a scoped role "
        "sees the servers it is scoped to."),
    "accounts_empty": i18n._(
        "This installation has no local account. Add one to sign in without Discord."),
    "accounts_local_off": i18n._(
        "The name-and-password door is switched off, so these accounts cannot sign in. Saving an "
        "account switches it on."),
    "column_account": i18n._("Account"),
    "column_roles": i18n._("Roles"),
    "column_scope": i18n._("Scope"),
    "column_actions": i18n._("Actions"),
    "scope_all": i18n._("all servers"),
    "scope_none": i18n._("—"),
    "edit_account": i18n._("Edit %(name)s"),
    "delete_account": i18n._("Delete %(name)s"),
    "unreadable": i18n._(
        "This page could not read the service configuration, so it cannot show the accounts. "
        "Nothing here is saved."),
    "cluster_tag": i18n._("cluster"),
    # the account editor
    "account_new": i18n._("New account"),
    "account_existing": i18n._("local"),
    "account_lead_new": i18n._(
        "A new local account. It can sign in as soon as it is saved — no restart."),
    "account_lead_edit": i18n._(
        "One local account. A save applies to the next request this account makes — no restart. A "
        "session that is already open stays signed in; its roles are read from the configuration "
        "again on its next request."),
    "field_name": i18n._("name"),
    "name_help": i18n._("The name typed in the sign-in form. Renaming keeps the password."),
    "field_password": i18n._("password"),
    "password_new": i18n._("New password"),
    "password_repeat": i18n._("Repeat it"),
    "password_help": i18n._(
        "Leave both empty to keep the current password. Only the hash is stored."),
    "password_required_help": i18n._(
        "At least %(minimum)s characters. Only the hash is stored."),
    "field_roles": i18n._("roles"),
    "roles_help": i18n._(
        "These are the role names this installation defines. Admin and DCS Admin see every server; "
        "which page a role opens is the Access page's matrix."),
    "field_scope": i18n._("scope"),
    "scope_help": i18n._(
        "Needed by an account without a cluster role: with no scope it can sign in and see nothing. "
        "An account that holds Admin or DCS Admin sees everything regardless."),
    "scope_option": i18n._("managed_by of %(count)s server(s)"),
    "scope_undeclared": i18n._("no server declares it right now"),
    "scope_no_servers": i18n._(
        "No server declares a managed_by value yet, so there is nothing to scope an account to."),
    "save": i18n._("Save"),
    "cancel": i18n._("Cancel"),
    "delete_card": i18n._("Delete this account"),
    "delete_help": i18n._(
        "The password goes with it. Sessions it has open end on their next request."),
    # the Discord card
    "discord_configured": i18n._("configured"),
    "discord_not_configured": i18n._("not configured"),
    "discord_lead_off": i18n._(
        "Nobody signs in with Discord yet. Connect the application and the sign-in page grows a "
        "second button beside the name-and-password form."),
    "discord_lead_on": i18n._(
        "Discord is a second door into this console. The roles a visitor holds in the guild decide "
        "what they may do; the mapping below is where."),
    "field_redirect": i18n._("redirect uri"),
    "copy": i18n._("Copy"),
    "redirect_help": i18n._(
        "Paste this into the Discord application's OAuth2 redirects, exactly as written. Here it is "
        "built from the public base URL on this page, and the code builds it the same way — from "
        "the configuration, never from the request."),
    "redirect_missing": i18n._(
        "Set the public base URL and this address follows: the code builds it as that origin plus "
        "/auth/discord/callback."),
    "field_client_id": i18n._("client id"),
    "field_client_secret": i18n._("client secret"),
    "secret_help": i18n._(
        "Stored in this installation's secret store, never written into the configuration file. "
        "Leave it empty to keep the secret that is stored."),
    "secret_kept": i18n._("A secret is stored. Paste a new one to replace it."),
    "secret_missing": i18n._("No secret is stored yet."),
    "field_base_url": i18n._("public base url"),
    "base_url_help": i18n._(
        "The address a browser uses to reach this console. The redirect URI is compared against "
        "it, so a reverse proxy has to forward the same scheme and host."),
    "field_auto_start": i18n._("auto start"),
    "auto_start_label": i18n._("Open Discord straight away"),
    "auto_start_help": i18n._(
        "On, a refused page sends the visitor into Discord with no sign-in page in between. It only "
        "takes effect while Discord is the only door — as long as a local account exists, the "
        "sign-in page is where the visitor chooses."),
    "test_connection": i18n._("Test connection"),
    "turn_on": i18n._("Turn on Discord sign-in"),
    "turn_off": i18n._("Turn off Discord sign-in"),
    "role_map_title": i18n._("What a Discord member may do"),
    "read_only_tag": i18n._("read-only"),
    "role_map_lead": i18n._(
        "A Discord visitor is not an account here: their rights come from the guild roles they "
        "hold, mapped in the bot's own configuration. This is that mapping, as the bot reads it."),
    "role_map_unreadable": i18n._(
        "The bot or its Discord guild cannot be read right now, so this mapping cannot be shown."),
    "role_map_column_role": i18n._("Console role"),
    "role_map_column_granted": i18n._("Granted by"),
    "role_map_none": i18n._("no Discord role grants it"),
    "role_map_missing": i18n._("this role does not exist in the guild"),
    # what a save says
    "saved_account": i18n._("Account %(name)s saved — in effect now, no restart."),
    "deleted_account": i18n._("Account %(name)s deleted — in effect now, no restart."),
    "saved_discord": i18n._("Discord sign-in saved — in effect now, no restart."),
    "test_ok": i18n._("Discord accepted these credentials — the application and its secret match."),
    "test_failed": i18n._("Nothing was stored: Discord refused these credentials (%(reason)s)."),
    "test_skipped": i18n._(
        "Nothing was tested: fill in the client id and the client secret first."),
}

#: ONE sentence per refusal kind. Read by the save (a one-shot notice) and by nothing else, so a
#: refusal cannot be worded twice.
REFUSALS: dict[str, str] = {
    "read_only": i18n._("Nothing was saved: the service configuration could not be read."),
    "name_required": i18n._("Nothing was saved: an account needs a name."),
    "duplicate": i18n._("Nothing was saved: an account named %(name)s already exists."),
    "password_missing": i18n._("Nothing was saved: a new account needs a password."),
    "password_mismatch": i18n._("Nothing was saved: the two passwords are not the same."),
    "password_short": i18n._(
        "Nothing was saved: the password must be at least %(minimum)s characters."),
    "password_long": i18n._(
        "Nothing was saved: the password must be at most %(maximum)s characters."),
    "unknown_role": i18n._(
        "Nothing was saved: %(role)s is not a role this installation defines."),
    "unknown_scope": i18n._(
        "Nothing was saved: no server declares %(value)s in its managed_by."),
    "scope_required": i18n._(
        "Nothing was saved: %(name)s holds no cluster role and no scope, so it could sign in and "
        "see nothing. Give it a scope, or a cluster role."),
    "last_admin": i18n._(
        "Nothing was saved: %(name)s is the last account holding Admin, and the console would be "
        "left without one."),
    "not_found": i18n._("Nothing was saved: there is no account named %(name)s."),
    "discord_client_id": i18n._(
        "Nothing was saved: the client id must be the numeric id of the Discord application."),
    "discord_base_url": i18n._(
        "Nothing was saved: the public base URL must be an absolute http:// or https:// address."),
    "discord_secret": i18n._(
        "Nothing was saved: Discord needs a client secret — paste it here once and it is kept in "
        "the secret store."),
}

#: the config file, relative to the install's config directory
CONFIG_RELATIVE: tuple[str, ...] = ("services", "webservice.yaml")
#: the top-level block the service reads (``Service.get_config`` returns DEFAULT)
CONFIG_BLOCK = "DEFAULT"


# --------------------------------------------------------------------------- the configuration

def config_path(config_dir: str | Path) -> Path:
    """The service config file this page reads and writes."""
    return Path(config_dir).joinpath(*CONFIG_RELATIVE)


def service_block(config_dir: str | Path) -> tuple[Mapping, bool]:
    """``(the DEFAULT block, readable)``.

    A missing file is not an error — it means nothing is configured yet, and the page offers the
    defaults. An unreadable one IS reported, so the page can say so instead of rendering an empty
    account list as if the installation had none.
    """
    path = config_path(config_dir)
    if not path.exists():
        return {}, True
    try:
        document = configwrite.load_config_file(path)
    except configwrite.ConfigWriteError as ex:
        log.error("User management: could not read '%s' (%s).", path, ex)
        return {}, False
    if not isinstance(document, Mapping):
        return {}, True
    block = document.get(CONFIG_BLOCK)
    return (block if isinstance(block, Mapping) else {}), True


def _auth(block: Mapping) -> Mapping:
    """``block['auth']`` as a mapping (an absent or malformed one reads as empty)."""
    auth = block.get("auth") if isinstance(block, Mapping) else None
    return auth if isinstance(auth, Mapping) else {}


def _local(block: Mapping) -> Mapping:
    local = _auth(block).get("local")
    return local if isinstance(local, Mapping) else {}


def _discord(block: Mapping) -> Mapping:
    discord = _auth(block).get("discord")
    return discord if isinstance(discord, Mapping) else {}


# --------------------------------------------------------------------------- the accounts

def scope_of(roles: Iterable[str], scope: Iterable[str]) -> tuple[str, tuple[str, ...]]:
    """How an account's scope READS: ``(kind, tokens)``, ``kind`` in ``all`` / ``tokens`` / ``none``.

    A cluster role (``scope.CLUSTER_ROLES``) sees every server whatever it declares, so its scope
    reads ``all``; otherwise the declared ``managed_by`` values are the answer, and no declaration
    means the account sees nothing — the fail-closed rule the login applies.
    """
    tokens = tuple(str(value) for value in (scope or ()) if str(value).strip())
    if set(roles or ()) & set(CLUSTER_ROLES):
        return "all", tokens
    return ("tokens", tokens) if tokens else ("none", ())


def accounts(config_dir: str | Path) -> tuple[list[dict], bool]:
    """Every local account as a row, plus whether the block could be read at all.

    Read through :func:`services.webservice.auth.local.parse_users` — the login's own parser — so an
    account this page lists is an account that can sign in, and a block the login would refuse is
    reported here rather than rendered as a shorter list.
    """
    block, readable = service_block(config_dir)
    if not readable:
        return [], False
    local = _local(block)
    try:
        users = local_auth.parse_users(dict(local), config_dir=config_dir)
    except ValueError as ex:
        log.error("User management: auth.local could not be read (%s).", ex)
        return [], False
    rows: list[dict] = []
    for user in users:
        kind, tokens = scope_of(user.roles, user.scope)
        rows.append({"name": user.username, "roles": list(user.roles),
                     "scope_kind": kind, "scope": list(tokens),
                     "admin": ADMIN_ROLE in user.roles})
    return rows, True


def local_enabled(config_dir: str | Path) -> bool:
    """Whether the name-and-password door is switched on in the file."""
    block, _readable = service_block(config_dir)
    return _local(block).get("enabled", False) is True


def account(config_dir: str | Path, name: str | None) -> dict | None:
    """ONE account's stored values, or ``None`` when it does not exist (and for "add")."""
    if not name:
        return None
    block, readable = service_block(config_dir)
    if not readable:
        return None
    try:
        users = local_auth.parse_users(dict(_local(block)), config_dir=config_dir)
    except ValueError:
        return None
    for user in users:
        if user.username == name:
            return {"name": user.username, "roles": list(user.roles),
                    "scope": list(user.scope)}
    return None


def role_options(config_dir: str | Path) -> list[dict]:
    """The role names this installation defines, in a stable order, marked by their scope.

    Read through the login's own :func:`…local.known_role_names`, so the picker can never offer a
    name the save (and the startup) would refuse.
    """
    names = sorted(local_auth.known_role_names(config_dir))
    cluster = set(CLUSTER_ROLES)
    return [{"name": name, "cluster": name in cluster} for name in names]


def live_scope_values() -> list[tuple[str, int]]:
    """Every ``managed_by`` value the servers declare, with how many servers declare it.

    Read IN-PROCESS from the running bot (:func:`readmodels.serverconfig.live_bot` through
    ``scope.gather_live_scope``), never over the network and never from the server files: the values
    an operator may scope an account to are the ones the running cluster actually carries. No bot
    (an early start, a takeover, a headless install) answers ``[]`` — the caller says so instead of
    rendering an empty picker as if nothing were declared.
    """
    from ..readmodels import serverconfig
    from .. import scope as scope_api

    bot = serverconfig.live_bot()
    if bot is None:
        return []
    try:
        servers, _roles = scope_api.gather_live_scope(bot)
    except Exception:  # noqa: BLE001 - a render must never fail for a picker
        log.exception("User management: the servers' managed_by values could not be read.")
        return []
    counts: dict[str, int] = {}
    for _name, values in servers:
        for value in values:
            text = str(value)
            counts[text] = counts.get(text, 0) + 1
    return sorted(counts.items(), key=lambda pair: pair[0].casefold())


def scope_options(extra: Iterable[str] = ()) -> list[dict]:
    """The scope picker's rows: the value, and how many servers name it.

    *extra* is the value set the ACCOUNT being edited already carries. Those are offered even when
    no server declares them any more (a renamed ``managed_by``, a bot that is not up), because a
    picker that silently dropped a stored value would narrow the account on the next save — the same
    rule the Audit page's selects follow for a value the list no longer holds. Such a row reads as
    ``count 0`` and the template says what that means.
    """
    counts = dict(live_scope_values())
    rows = [{"value": value, "count": count} for value, count in counts.items()]
    for value in extra or ():
        text = str(value)
        if text and text not in counts:
            rows.append({"value": text, "count": 0})
    return sorted(rows, key=lambda row: row["value"].casefold())


def admins(users: Sequence) -> set[str]:
    """The names of the accounts holding ``Admin`` (:data:`..scope.ADMIN_ROLE`)."""
    held: set[str] = set()
    for user in users or ():
        roles = getattr(user, "roles", None)
        if roles is None and isinstance(user, Mapping):
            roles = user.get("roles")
        name = getattr(user, "username", None) or (user.get("username") if isinstance(user, Mapping)
                                                  else None)
        if name and ADMIN_ROLE in set(roles or ()):
            held.add(str(name))
    return held


def _stored_users(config_dir: str | Path) -> tuple[tuple, bool]:
    """``(parsed accounts, readable)`` — the state a change is validated AGAINST."""
    block, readable = service_block(config_dir)
    if not readable:
        return (), False
    try:
        return local_auth.parse_users(dict(_local(block)), config_dir=config_dir), True
    except ValueError as ex:
        log.error("User management: auth.local could not be read (%s).", ex)
        return (), False


def validate_account(*, original: str | None, name: str, password: str, repeat: str,
                     roles: Sequence[str], scope: Sequence[str],
                     config_dir: str | Path) -> tuple[dict | None, str]:
    """The account a posted form describes, or the ONE sentence its refusal is shown with.

    Every rule of the page lives here and is checked in this order: the name (present, not taken),
    the password pair (equal; a new one long enough and within ``MAX_PASSWORD_LENGTH``), every role
    name against the installation's own list, every scope value against what the servers declare,
    and finally the account's reach (a non-cluster role needs a scope, or it would sign in and see
    nothing). ``original`` is the name being edited (``None`` for a new account); an unchanged
    password is signalled by BOTH fields arriving empty, and only then is the stored hash kept.
    """
    users, readable = _stored_users(config_dir)
    if not readable:
        return None, REFUSALS["read_only"]

    trimmed = str(name or "").strip()
    if not trimmed:
        return None, REFUSALS["name_required"]
    if trimmed != (original or "") and any(user.username == trimmed for user in users):
        return None, REFUSALS["duplicate"] % {"name": trimmed}

    known = local_auth.known_role_names(config_dir)
    chosen: list[str] = []
    for role in roles or ():
        text = str(role).strip()
        if not text:
            continue
        if text not in known:
            return None, REFUSALS["unknown_role"] % {"role": text}
        if text not in chosen:
            chosen.append(text)

    offered = {value for value, _count in live_scope_values()}
    stored = None
    if original:
        for user in users:
            if user.username == original:
                stored = user
    # a value the account ALREADY carries stays writable even when no server declares it any more:
    # refusing it would make an untouched account unsaveable after a managed_by rename
    offered |= set(stored.scope) if stored is not None else set()
    declared: list[str] = []
    for value in scope or ():
        text = str(value).strip()
        if not text:
            continue
        if text not in offered:
            return None, REFUSALS["unknown_scope"] % {"value": text}
        if text not in declared:
            declared.append(text)

    encoded = stored.password_hash if stored is not None else ""
    if password or repeat:
        if password != repeat:
            return None, REFUSALS["password_mismatch"]
        if len(password) < MIN_PASSWORD_LENGTH:
            return None, REFUSALS["password_short"] % {"minimum": MIN_PASSWORD_LENGTH}
        if len(password) > local_auth.MAX_PASSWORD_LENGTH:
            return None, REFUSALS["password_long"] % {"maximum": local_auth.MAX_PASSWORD_LENGTH}
        encoded = local_auth.hash_password(password)
    elif stored is None:
        return None, REFUSALS["password_missing"]

    if not (set(chosen) & set(CLUSTER_ROLES)) and not declared:
        return None, REFUSALS["scope_required"] % {"name": trimmed}

    return {"username": trimmed, "password_hash": encoded, "roles": chosen, "scope": declared}, ""


def _last_admin_refusal(users: Sequence, *, replacing: str | None,
                        roles: Sequence[str] | None) -> str:
    """The refusal when a change would leave NO account holding ``Admin``.

    ``replacing`` is the account being deleted (``roles=None``) or edited (``roles`` is its new role
    list). Only a change that TAKES the count to zero while it was above zero is refused: a
    configuration that was already without an Admin must not block every unrelated save.
    """
    if not admins(users):
        return ""
    after: set[str] = set()
    for user in users:
        if user.username == replacing:
            # a DELETE (``roles=None``) is the account holding NOTHING afterwards; an edit holds
            # whatever the form posted
            held = set(roles) if roles is not None else set()
        else:
            held = set(user.roles)
        if ADMIN_ROLE in held:
            after.add(user.username)
    if after:
        return ""
    return REFUSALS["last_admin"] % {"name": replacing or ""}



def _block(document: Any) -> MutableMapping:
    """The service's ``DEFAULT`` mapping, created when the file has none yet."""
    from ruamel.yaml.comments import CommentedMap

    if not isinstance(document, MutableMapping):
        raise configwrite.ConfigWriteError(
            "The service configuration is not a mapping; the accounts cannot be written.")
    block = document.get(CONFIG_BLOCK) if hasattr(document, "get") else None
    if not isinstance(block, MutableMapping):
        block = CommentedMap()
        document[CONFIG_BLOCK] = block
    return block


def _local_map(block: MutableMapping) -> MutableMapping:
    """``block['auth']['local']``, created when absent."""
    from ruamel.yaml.comments import CommentedMap

    auth = block.get("auth")
    if not isinstance(auth, MutableMapping):
        auth = CommentedMap()
        block["auth"] = auth
    local = auth.get("local")
    if not isinstance(local, MutableMapping):
        local = CommentedMap()
        auth["local"] = local
    return local


def _flow(values: Iterable[str]) -> Any:
    """A YAML flow sequence (``[Admin]``), the style the documented block uses."""
    from ruamel.yaml.comments import CommentedSeq

    sequence = CommentedSeq(list(values))
    sequence.fa.set_flow_style()
    return sequence


def _replace_in_place(entry: Any, key: str, values: Iterable[str]) -> None:
    """Set ``entry[key]`` to *values*, keeping the sequence the file already carries.

    Mutating the stored sequence (rather than assigning a fresh one) keeps its FLOW STYLE, so an
    entry written as ``roles: [Admin]`` stays one line instead of being reflowed into a block list
    by the round-trip — the change the diff shows is then only the value that changed.
    """
    current = entry.get(key)
    values = list(values)
    if isinstance(current, list):
        del current[:]
        current.extend(values)
        return
    entry[key] = _flow(values)


def _entry(account_values: Mapping) -> Any:
    """One NEW ``auth.local.users`` entry, in the schema's own key order and style."""
    from ruamel.yaml.comments import CommentedMap

    entry = CommentedMap()
    entry["username"] = account_values["username"]
    entry["password_hash"] = account_values["password_hash"]
    entry["roles"] = _flow(account_values["roles"])
    if account_values.get("scope"):
        entry["scope"] = _flow(account_values["scope"])
    return entry


def _entries(local: MutableMapping) -> list:
    """The ``users`` sequence of *local*, created when the block has none."""
    from ruamel.yaml.comments import CommentedSeq

    users = local.get("users")
    if not isinstance(users, list):
        users = CommentedSeq()
        local["users"] = users
    return users


def save_account(config_dir: str | Path, values: Mapping, *,
                 expect_revision: str | None = None) -> configwrite.SaveResult:
    """Write ONE account: append it, or edit the entry it renames IN PLACE.

    Only the entry that changed is touched: every other entry keeps its own values, key order AND
    sequence style, because the round-trip document is edited rather than rebuilt from a parsed copy.
    The rest of the file is untouched by construction (the config primitive's job).
    """
    path = config_path(config_dir)

    def mutate(document: Any) -> None:
        block = _block(document)
        local = _local_map(block)
        # AN ADDED ACCOUNT MUST BE ABLE TO SIGN IN: the door it uses is this flag, and a page that
        # stored an account behind a switched-off door would store a credential nobody can use.
        local["enabled"] = True
        original = str(values.get("original") or "")
        entries = _entries(local)
        target = None
        if original:
            for entry in entries:
                if isinstance(entry, MutableMapping) and str(entry.get("username")) == original:
                    target = entry
                    break
        if target is None:
            entries.append(_entry(values))
            return
        target["username"] = values["username"]
        target["password_hash"] = values["password_hash"]
        _replace_in_place(target, "roles", values["roles"])
        if values.get("scope"):
            _replace_in_place(target, "scope", values["scope"])
        else:
            target.pop("scope", None)

    return configwrite.patch_config_file(path, mutate, schemas=access_page.schema_files(),
                                         expect_revision=expect_revision)


def delete_account(config_dir: str | Path, name: str, *,
                   expect_revision: str | None = None) -> configwrite.SaveResult:
    """Remove ONE entry from the ``users`` sequence; every other entry is left exactly as it was."""
    path = config_path(config_dir)

    def mutate(document: Any) -> None:
        local = _local_map(_block(document))
        entries = _entries(local)
        for index, entry in enumerate(entries):
            if isinstance(entry, MutableMapping) and str(entry.get("username")) == name:
                del entries[index]
                return

    return configwrite.patch_config_file(path, mutate, schemas=access_page.schema_files(),
                                         expect_revision=expect_revision)


# --------------------------------------------------------------------------- the Discord card

def secret_key(block: Mapping) -> str:
    """The secret-store key this installation uses (the configured one, else the default)."""
    key = str(_discord(block).get("client_secret_key") or "").strip()
    return key or DEFAULT_CLIENT_SECRET_KEY


def secret_stored(config_dir: str | Path, key: str) -> bool:
    """Whether the secret store holds a value under *key* (never reading the value into the page)."""
    try:
        from core.utils.os import get_password

        return bool(str(get_password(key, config_dir=str(config_dir)) or ""))
    except Exception:  # noqa: BLE001 - a missing store is a "no", never a 500 on a render
        return False


def redirect_uri(base_url: str) -> str:
    """The installation-wide callback address: the public origin plus the auth route's own path.

    Built HERE from the configuration for DISPLAY, and built the same way by the login at runtime
    (``discord_oauth.DiscordOAuthBackend.redirect_uri``): the path is the absolute constant
    :data:`~..auth.discord_oauth.CALLBACK_PATH`, never the console's mount, because the auth routes
    keep their addresses when a public site takes the site root.
    """
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}{discord_oauth.CALLBACK_PATH}"


def discord_state(config_dir: str | Path) -> dict:
    """The Discord block as the card renders it: values, whether a secret is stored, the state."""
    block, readable = service_block(config_dir)
    discord = _discord(block)
    base_url = str(_auth(block).get("public_base_url") or "").strip()
    key = secret_key(block)
    has_secret = readable and secret_stored(config_dir, key)
    client_id = str(discord.get("client_id") or "").strip()
    enabled = discord.get("enabled", False) is True
    return {
        "readable": readable,
        "enabled": enabled,
        "client_id": client_id,
        "client_secret_key": key,
        "public_base_url": base_url,
        "auto_start": discord.get("auto_start", False) is True,
        "has_secret": has_secret,
        "configured": enabled and bool(client_id) and has_secret and bool(base_url),
        "redirect_uri": redirect_uri(base_url),
    }


def _validated_discord(form) -> tuple[dict | None, str]:
    """The values a posted Discord form describes, or the refusal sentence it is shown with."""
    client_id = _text(form.get(FIELD_CLIENT_ID)).strip()
    secret = _text(form.get(FIELD_CLIENT_SECRET)).strip()
    key = _text(form.get(FIELD_CLIENT_SECRET_KEY)).strip() or DEFAULT_CLIENT_SECRET_KEY
    base_url = _text(form.get(FIELD_BASE_URL)).strip()
    auto_start = _text(form.get(FIELD_AUTO_START)) in ("1", "true", "on", "yes")
    if client_id and not re.fullmatch(r"\d{5,25}", client_id):
        return None, REFUSALS["discord_client_id"]
    if base_url and not base_url.startswith(("http://", "https://")):
        return None, REFUSALS["discord_base_url"]
    return {"client_id": client_id, "client_secret": secret, "client_secret_key": key,
            "public_base_url": base_url.rstrip("/"), "auto_start": auto_start}, ""


def _stored_secret(config_dir: str | Path, key: str) -> str | None:
    """The value the store holds under *key* right now, or ``None`` when it holds nothing.

    Absence is not an error: ``core.utils.os.get_password`` raises ``ValueError`` for a key it does
    not have, and an empty value reads as "nothing stored" so a rollback removes the key rather than
    leaving an empty one.
    """
    try:
        from core.utils.os import get_password

        return str(get_password(key, config_dir=str(config_dir)) or "") or None
    except Exception:  # noqa: BLE001 - an unreadable slot is "nothing stored"
        return None


def _restore_secret(config_dir: str | Path, key: str, previous: str | None) -> None:
    """Put the store back the way it was: the previous value, or no key at all.

    The caller is unwinding a refusal, so nothing raised here may replace that refusal. A rollback
    that itself fails is CRITICAL: the file will not name this key, but the store now holds a value
    nothing reads. The value is never logged.
    """
    try:
        from core.utils.os import delete_password, set_password

        if previous is None:
            delete_password(key, config_dir=str(config_dir))
        else:
            set_password(key, previous, config_dir=str(config_dir))
    except Exception:  # noqa: BLE001 - the config write's own refusal is what the page reports
        log.critical("User management: the client secret under key '%s' could not be rolled back "
                     "after a refused configuration write.", key, exc_info=True)


def save_discord(config_dir: str | Path, values: Mapping, *, enabled: bool,
                 expect_revision: str | None = None) -> configwrite.SaveResult:
    """Write ``auth.discord`` and ``auth.public_base_url``; store the secret when one is typed.

    THE SECRET GOES TO THE STORE FIRST (``core.utils.os.set_password`` — the same helper the
    startup's ``secure_client_secret`` uses), and the file is written only after it landed: a file
    that switched the door on against a secret the store does not hold would refuse every sign-in.
    ``client_secret_key`` is written explicitly, so the key the value was stored under is the key the
    login reads. The inline ``client_secret`` is never written.

    AND THE STORE IS PUT BACK WHEN THE WRITE IS REFUSED. A refused write (a stale revision, a
    document the schema refuses, an unwritable file) leaves the store exactly as it was found — the
    previous value under the key, or no key when there was none — before the refusal is re-raised, so
    a typed replacement secret cannot outlive a save that never landed.
    """
    path = config_path(config_dir)
    secret = str(values.get("client_secret") or "").strip()
    key = str(values.get("client_secret_key") or "").strip() or DEFAULT_CLIENT_SECRET_KEY
    previous: str | None = None
    stored = False
    if secret:
        from core.utils.os import set_password

        previous = _stored_secret(config_dir, key)
        set_password(key, secret, config_dir=str(config_dir))
        stored = True

    def mutate(document: Any) -> None:
        from ruamel.yaml.comments import CommentedMap

        block = _block(document)
        auth = block.get("auth")
        if not isinstance(auth, MutableMapping):
            auth = CommentedMap()
            block["auth"] = auth
        if values.get("public_base_url"):
            auth["public_base_url"] = values["public_base_url"]
        discord = auth.get("discord")
        if not isinstance(discord, MutableMapping):
            discord = CommentedMap()
            auth["discord"] = discord
        discord["enabled"] = bool(enabled)
        if values.get("client_id"):
            # the schema declares client_id an INT, so the digits are written as one
            discord["client_id"] = int(values["client_id"])
        discord["client_secret_key"] = key
        discord["auto_start"] = bool(values.get("auto_start"))
        # an inline secret is a second copy of a stored credential: never written, and dropped when
        # a hand-edited file still carries one
        discord.pop("client_secret", None)

    try:
        return configwrite.patch_config_file(path, mutate, schemas=access_page.schema_files(),
                                             expect_revision=expect_revision)
    except BaseException:
        # ANY failure of the write — the stale revision, a schema refusal, a file that cannot be
        # replaced — unwinds the store to the value it held before this call
        if stored:
            _restore_secret(config_dir, key, previous)
        raise


async def check_credentials(client_id: str, client_secret: str) -> tuple[bool, str]:
    """Ask Discord whether this id and secret belong together. Stores NOTHING.

    The token endpoint with the ``client_credentials`` grant is the one call that answers exactly
    that question: a matching pair returns a token, a wrong pair is refused with ``invalid_client``.
    The round-trip and the body are bounded like every other Discord call in this console
    (``discord_oauth.TIMEOUT_SECONDS`` / ``MAX_RESPONSE_BYTES``), and the refusal is passed through as
    Discord worded it — ``error`` and ``error_description``, never the secret.
    """
    payload = {"grant_type": "client_credentials", "scope": "identify"}
    timeout = aiohttp.ClientTimeout(total=discord_oauth.TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.post(discord_oauth.TOKEN_URL, data=payload,
                                 auth=aiohttp.BasicAuth(client_id, client_secret),
                                 headers={"Accept": "application/json"}) as response:
                body = await response.content.read(discord_oauth.MAX_RESPONSE_BYTES + 1)
                if len(body) > discord_oauth.MAX_RESPONSE_BYTES:
                    return False, "the answer was larger than this console accepts"
                if response.status == 200:
                    return True, ""
                detail = _discord_error(body)
                return False, detail or f"Discord answered HTTP {response.status}"
    except (aiohttp.ClientError, TimeoutError, OSError) as ex:
        return False, f"the request to Discord failed ({type(ex).__name__})"


def _discord_error(body: bytes) -> str:
    """Discord's own ``error``/``error_description`` from a refusal body, or ``""``."""
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(data, Mapping):
        return ""
    error = str(data.get("error") or "").strip()
    description = str(data.get("error_description") or "").strip()
    return ": ".join(part for part in (error, description) if part)


# --------------------------------------------------------------------------- the role map

def role_map(config_dir: str | Path) -> dict:
    """The bot's own console-role → Discord-role mapping, read-only.

    The MAPPING is ``bot.yaml -> roles:`` (:func:`…local.read_bot_roles`) — the bot's DISCORD meaning
    of that block, shared with the Discord commands, so this table shows what the bot itself
    resolves. The GUILD is read in-process (:func:`readmodels.serverconfig.live_bot` and its
    ``guild_role_groups`` helper) for one purpose: saying whether each mapped Discord role still
    exists, because a rename is an access change and an empty column would hide it.

    ``readable`` is False when the bot or its guild cannot be read: the template then renders ONE
    sentence instead of an empty table, which would read as "no role grants anything".
    """
    from ..readmodels import serverconfig

    mapping = local_auth.read_bot_roles(config_dir)
    bot = serverconfig.live_bot()
    guild_names: set[str] = set()
    if bot is not None:
        try:
            for group in serverconfig.guild_role_groups(bot):
                for option in group.options:
                    guild_names.add(str(option.label).lstrip("@"))
        except Exception:  # noqa: BLE001 - a read model must never break a render
            log.exception("User management: the guild's roles could not be read.")
            guild_names = set()
    readable = bool(mapping) and bool(guild_names)
    rows = [{"role": role,
             "discord": [{"name": name, "present": name in guild_names} for name in roles]}
            for role, roles in mapping.items()]
    return {"readable": readable, "rows": rows}


# --------------------------------------------------------------------------- the page

def _text(value: Any) -> str:
    """A form value as text (``None`` -> ``""``)."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _getlist(form, name: str) -> list[str]:
    """Every posted value of *name*, as text (a single value is the one-entry list)."""
    try:
        values = form.getlist(name)
    except AttributeError:                      # a plain mapping in a unit test
        value = form.get(name)
        values = [] if value is None else (value if isinstance(value, (list, tuple)) else [value])
    return [str(value) for value in values if str(value).strip()]


def _tab(request: Request) -> str:
    """The tab the request asks for; anything unknown renders the ACCOUNTS tab."""
    asked = _text(request.query_params.get(QUERY_TAB)).strip().lower()
    return TAB_DISCORD_KEY if asked == TAB_DISCORD_KEY else TAB_ACCOUNTS_KEY


def _shell(request: Request, title: str, lead: str, *, crumb_target: str | None = None) -> dict:
    """The chrome every view of this page renders (the rail, the chip, the marker, the pills)."""
    from .. import readmodels

    registrar = getattr(request.app.state, "webui_registrar", None)
    state = readmodels.overview(dashboard_page.request_source(request),
                                level=dashboard_page.log_level(request))
    context = _defaults()
    context.update({
        "title": title,
        "page_title": title,
        "lead": lead,
        "crumb": dashboard_page.crumb(NAV_GROUP_LABEL, PAGE_TITLE, target=crumb_target),
        "nav_groups": dashboard_page.nav_groups(registrar, permissions.role_names_for(request),
                                                current=USERS_PATH,
                                                manager=permissions.manages_console(request)),
        "user": dashboard_page.identity_summary(request),
        "env": dashboard_page.environment_marker(state),
        "pills": dashboard_page.status_pills(state),
        "text": TEXT,
        "notice": actions_page.pop_notice(request),
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
        "view_field": FIELD_VIEW,
        "revision_field": FIELD_REVISION,
        "users_path": mount.url(USERS_PATH),
        "account_path": mount.url(ACCOUNT_PATH),
        "discord_tab_url": f"{mount.url(USERS_PATH)}?{urlencode({QUERY_TAB: TAB_DISCORD_KEY})}",
    })
    return context


#: Every name the template reads, with a value that renders the empty state. A context starts from
#: this mapping, so a view that does not use a section still OWNS its keys — the environment runs
#: StrictUndefined, and one missing name is a 500 on a page whose other half is fine.
def _defaults() -> dict:
    return {
        "tabs": [],
        "accounts": [],
        "account_count": 0,
        "readable": True,
        "local_enabled": True,
        "discord": {"readable": True, "enabled": False, "client_id": "", "public_base_url": "",
                    "auto_start": False, "has_secret": False, "configured": False,
                    "redirect_uri": "", "client_secret_key": DEFAULT_CLIENT_SECRET_KEY},
        "role_map": {"readable": False, "rows": []},
        "creating": False,
        "missing": False,
        "account": {"name": "", "roles": [], "scope": []},
        "roles": [],
        "scope_options": [],
        "revision": "",
        "minimum_password": MIN_PASSWORD_LENGTH,
        "max_password": local_auth.MAX_PASSWORD_LENGTH,
        "discord_save_path": mount.url(DISCORD_SAVE_PATH),
        "discord_test_path": mount.url(DISCORD_TEST_PATH),
        "save_path": mount.url(ACCOUNT_SAVE_PATH),
        "delete_path": mount.url(ACCOUNT_DELETE_PATH),
        "back_url": mount.url(USERS_PATH),
        "action_field": FIELD_ACTION,
        "action_disable": ACTION_DISABLE,
        "client_id_field": FIELD_CLIENT_ID,
        "client_secret_field": FIELD_CLIENT_SECRET,
        "client_secret_key_field": FIELD_CLIENT_SECRET_KEY,
        "base_url_field": FIELD_BASE_URL,
        "auto_start_field": FIELD_AUTO_START,
        "default_secret_key": DEFAULT_CLIENT_SECRET_KEY,
        "username_field": FIELD_USERNAME,
        "password_field": FIELD_PASSWORD,
        "password_repeat_field": FIELD_PASSWORD_REPEAT,
        "roles_field": FIELD_ROLES,
        "scope_field": FIELD_SCOPE,
        "subject_field": FIELD_SUBJECT,
    }


def users_context(request: Request) -> dict:
    """Everything the list view AND the Discord view render, in one value."""
    config_dir = getattr(request.app.state, "webui_config_dir", None) or "config"
    tab = _tab(request)
    rows, readable = accounts(config_dir)
    context = _shell(request, PAGE_TITLE, PAGE_LEAD)
    context.update({
        "view": tab,
        "tabs": [
            {"label": TAB_ACCOUNTS, "active": tab == TAB_ACCOUNTS, "tag": len(rows),
             "url": f"{mount.url(USERS_PATH)}?{urlencode({QUERY_TAB: TAB_ACCOUNTS_KEY})}"},
            {"label": TAB_DISCORD, "active": tab == TAB_DISCORD_KEY, "tag": None,
             "url": context["discord_tab_url"]},
        ],
        "accounts": rows,
        "account_count": len(rows),
        "readable": readable,
        "revision": configwrite.config_revision(config_path(config_dir)),
        "local_enabled": local_enabled(config_dir),
        "discord": discord_state(config_dir),
        # the role map is the Discord tab's second card and reads the running bot: it is not built
        # for the accounts tab, where nothing renders it
        "role_map": role_map(config_dir) if tab == TAB_DISCORD_KEY else _defaults()["role_map"],
        "discord_save_path": mount.url(DISCORD_SAVE_PATH),
        "discord_test_path": mount.url(DISCORD_TEST_PATH),
        "action_field": FIELD_ACTION,
        "action_disable": ACTION_DISABLE,
        "client_id_field": FIELD_CLIENT_ID,
        "client_secret_field": FIELD_CLIENT_SECRET,
        "client_secret_key_field": FIELD_CLIENT_SECRET_KEY,
        "base_url_field": FIELD_BASE_URL,
        "auto_start_field": FIELD_AUTO_START,
        "default_secret_key": DEFAULT_CLIENT_SECRET_KEY,
    })
    return context


def account_context(request: Request) -> dict:
    """Everything the account editor renders — an existing account, or an empty new one."""
    config_dir = getattr(request.app.state, "webui_config_dir", None) or "config"
    name = _text(request.query_params.get(QUERY_NAME)).strip()
    stored = account(config_dir, name)
    creating = stored is None
    title = (stored or {}).get("name") or TEXT["account_new"]
    lead = TEXT["account_lead_new"] if creating else TEXT["account_lead_edit"]
    context = _shell(request, title, lead,
                     crumb_target=None if creating else (stored or {}).get("name"))
    context.update({
        "view": "account",
        "creating": creating,
        "account": stored or {"name": name, "roles": [], "scope": []},
        "roles": role_options(config_dir),
        "scope_options": scope_options((stored or {}).get("scope") or ()),
        "save_path": mount.url(ACCOUNT_SAVE_PATH),
        "delete_path": mount.url(ACCOUNT_DELETE_PATH),
        "back_url": mount.url(USERS_PATH),
        "username_field": FIELD_USERNAME,
        "password_field": FIELD_PASSWORD,
        "password_repeat_field": FIELD_PASSWORD_REPEAT,
        "roles_field": FIELD_ROLES,
        "scope_field": FIELD_SCOPE,
        "subject_field": FIELD_SUBJECT,
        "minimum_password": MIN_PASSWORD_LENGTH,
        "max_password": local_auth.MAX_PASSWORD_LENGTH,
        "revision": configwrite.config_revision(config_path(config_dir)),
    })
    return context


def _notice(request: Request, message: str, *, ok: bool) -> None:
    """Store this save's one-shot notice (the console's ONE shape, :func:`notices.store_notice`)."""
    if not store_notice(request, _text(message), ok=ok, refusal=True):
        log.debug("User management: no session to carry a notice.")


def _back(request: Request, form) -> str:
    """Where a refusal returns to — the view the form was rendered on, never a posted URL.

    The target is built from the console's own paths and the account name the form carried, so a
    crafted post cannot redirect anywhere but these two addresses.
    """
    view = _text(form.get(FIELD_VIEW)).strip()
    subject = _text(form.get(FIELD_SUBJECT)).strip()
    if view == "account" and subject:
        return f"{mount.url(ACCOUNT_PATH)}?{urlencode({QUERY_NAME: subject})}"
    return f"{mount.url(USERS_PATH)}?{urlencode({QUERY_TAB: TAB_ACCOUNTS_KEY})}"


def _reload(request: Request, config_dir: str | Path) -> bool:
    """Rebuild the identity layer in process; True when the next request sees the new file."""
    from .. import auth as auth_module

    try:
        auth_module.reload_auth(request.app, config_dir=config_dir)
        return True
    except Exception:  # noqa: BLE001 - the file IS written and valid; say so rather than 500
        log.exception("User management: the identity layer could not be rebuilt from '%s'.",
                      config_path(config_dir))
        return False


async def _save(request: Request) -> RedirectResponse:
    """Take the posted account, refuse it or write it, and make it live."""
    config_dir = getattr(request.app.state, "webui_config_dir", None) or "config"
    form = await request.form()
    original = _text(form.get(FIELD_SUBJECT)).strip() or None
    values, refusal = validate_account(
        original=original,
        name=_text(form.get(FIELD_USERNAME)),
        password=_text(form.get(FIELD_PASSWORD)),
        repeat=_text(form.get(FIELD_PASSWORD_REPEAT)),
        roles=_getlist(form, FIELD_ROLES),
        scope=_getlist(form, FIELD_SCOPE),
        config_dir=config_dir)
    users, _readable = _stored_users(config_dir)
    if not refusal:
        refusal = _last_admin_refusal(users, replacing=original,
                                      roles=(values or {}).get("roles") or [])
    if refusal or values is None:
        log.warning("User management: account save refused (%s).", refusal)
        _notice(request, refusal, ok=False)
        return RedirectResponse(_back(request, form), status_code=303)

    revision = form.get(FIELD_REVISION)
    try:
        save_account(config_dir, {**values, "original": original or ""},
                     expect_revision=revision if isinstance(revision, str) else None)
    except configwrite.StaleConfigRevision:
        _notice(request, access_page.SAVE_REFUSED_STALE, ok=False)
        return RedirectResponse(_back(request, form), status_code=303)
    except configwrite.ConfigWriteError as ex:
        _notice(request, i18n._("Nothing was saved: %(reason)s") % {"reason": str(ex)}, ok=False)
        return RedirectResponse(_back(request, form), status_code=303)

    log.info("User management: account '%s' saved (roles %s).", values["username"],
             ", ".join(values["roles"]) or "-")
    if not _reload(request, config_dir):
        _notice(request, i18n._(
            "Account %(name)s was written, but this process could not rebuild its identity layer; "
            "the next start applies it.") % {"name": values["username"]}, ok=False)
        return RedirectResponse(_back(request, form), status_code=303)
    _notice(request, TEXT["saved_account"] % {"name": values["username"]}, ok=True)
    return RedirectResponse(f"{mount.url(USERS_PATH)}?{urlencode({QUERY_TAB: TAB_ACCOUNTS_KEY})}",
                            status_code=303)


async def _delete(request: Request) -> RedirectResponse:
    """Delete the account the form names, unless it is the last one holding Admin."""
    config_dir = getattr(request.app.state, "webui_config_dir", None) or "config"
    form = await request.form()
    name = _text(form.get(FIELD_SUBJECT)).strip() or _text(form.get(FIELD_USERNAME)).strip()
    users, readable = _stored_users(config_dir)
    if not readable:
        _notice(request, REFUSALS["read_only"], ok=False)
        return RedirectResponse(_back(request, form), status_code=303)
    if not any(user.username == name for user in users):
        _notice(request, REFUSALS["not_found"] % {"name": name}, ok=False)
        return RedirectResponse(_back(request, form), status_code=303)
    refusal = _last_admin_refusal(users, replacing=name, roles=None)
    if refusal:
        log.warning("User management: account delete refused (%s).", refusal)
        _notice(request, refusal, ok=False)
        return RedirectResponse(_back(request, form), status_code=303)
    revision = form.get(FIELD_REVISION)
    try:
        delete_account(config_dir, name,
                       expect_revision=revision if isinstance(revision, str) else None)
    except configwrite.StaleConfigRevision:
        _notice(request, access_page.SAVE_REFUSED_STALE, ok=False)
        return RedirectResponse(_back(request, form), status_code=303)
    except configwrite.ConfigWriteError as ex:
        _notice(request, i18n._("Nothing was saved: %(reason)s") % {"reason": str(ex)}, ok=False)
        return RedirectResponse(_back(request, form), status_code=303)
    log.info("User management: account '%s' deleted.", name)
    _reload(request, config_dir)
    _notice(request, TEXT["deleted_account"] % {"name": name}, ok=True)
    return RedirectResponse(f"{mount.url(USERS_PATH)}?{urlencode({QUERY_TAB: TAB_ACCOUNTS_KEY})}",
                            status_code=303)


async def _save_discord(request: Request) -> RedirectResponse:
    """Write the Discord card, or turn the door off without clearing the setup."""
    config_dir = getattr(request.app.state, "webui_config_dir", None) or "config"
    form = await request.form()
    back = f"{mount.url(USERS_PATH)}?{urlencode({QUERY_TAB: TAB_DISCORD_KEY})}"
    disabling = _text(form.get(FIELD_ACTION)).strip() == ACTION_DISABLE
    values, refusal = _validated_discord(form)
    if values is None:
        _notice(request, refusal, ok=False)
        return RedirectResponse(back, status_code=303)
    if not disabling:
        stored = discord_state(config_dir)
        if not values["client_id"]:
            _notice(request, REFUSALS["discord_client_id"], ok=False)
            return RedirectResponse(back, status_code=303)
        if not values["public_base_url"]:
            _notice(request, REFUSALS["discord_base_url"], ok=False)
            return RedirectResponse(back, status_code=303)
        if not values["client_secret"] and not stored["has_secret"]:
            _notice(request, REFUSALS["discord_secret"], ok=False)
            return RedirectResponse(back, status_code=303)
    revision = form.get(FIELD_REVISION)
    try:
        save_discord(config_dir, values, enabled=not disabling,
                     expect_revision=revision if isinstance(revision, str) else None)
    except configwrite.StaleConfigRevision:
        _notice(request, access_page.SAVE_REFUSED_STALE, ok=False)
        return RedirectResponse(back, status_code=303)
    except configwrite.ConfigWriteError as ex:
        _notice(request, i18n._("Nothing was saved: %(reason)s") % {"reason": str(ex)}, ok=False)
        return RedirectResponse(back, status_code=303)
    log.info("User management: Discord sign-in %s.", "turned off" if disabling else "saved")
    if not _reload(request, config_dir):
        _notice(request, i18n._(
            "Discord sign-in was written, but this process could not rebuild its identity layer; "
            "the next start applies it."), ok=False)
        return RedirectResponse(back, status_code=303)
    _notice(request, TEXT["saved_discord"], ok=True)
    return RedirectResponse(back, status_code=303)


async def _test_discord(request: Request) -> RedirectResponse:
    """Ask Discord about the typed id and secret. Nothing is written, ever."""
    config_dir = getattr(request.app.state, "webui_config_dir", None) or "config"
    form = await request.form()
    back = f"{mount.url(USERS_PATH)}?{urlencode({QUERY_TAB: TAB_DISCORD_KEY})}"
    client_id = _text(form.get(FIELD_CLIENT_ID)).strip()
    secret = _text(form.get(FIELD_CLIENT_SECRET)).strip()
    if not secret:
        stored = discord_state(config_dir)
        key = _text(form.get(FIELD_CLIENT_SECRET_KEY)).strip() or stored["client_secret_key"]
        secret = _read_secret(config_dir, key)
    if not client_id or not secret:
        _notice(request, TEXT["test_skipped"], ok=False)
        return RedirectResponse(back, status_code=303)
    ok, reason = await check_credentials(client_id, secret)
    if ok:
        log.info("User management: Discord credentials accepted for client id '%s'.", client_id)
        _notice(request, TEXT["test_ok"], ok=True)
    else:
        log.warning("User management: Discord refused the credentials (%s).", reason)
        _notice(request, TEXT["test_failed"] % {"reason": reason}, ok=False)
    return RedirectResponse(back, status_code=303)


def _read_secret(config_dir: str | Path, key: str) -> str:
    """The stored secret under *key*, or ``""`` — only used to TEST credentials already stored."""
    try:
        from core.utils.os import get_password

        return str(get_password(key, config_dir=str(config_dir)) or "")
    except Exception:  # noqa: BLE001 - a missing store is "nothing to test"
        return ""


# --------------------------------------------------------------------------- the routes

def capabilities() -> dict[str, str]:
    """The capability declaration for every path this module registers."""
    declare()
    return {
        USERS_PATH: CAPABILITY_VIEW,
        ACCOUNT_PATH: CAPABILITY_VIEW,
        ACCOUNT_SAVE_PATH: CAPABILITY_WRITE,
        ACCOUNT_DELETE_PATH: CAPABILITY_WRITE,
        DISCORD_SAVE_PATH: CAPABILITY_WRITE,
        DISCORD_TEST_PATH: CAPABILITY_WRITE,
    }


def nav_items() -> tuple:
    """The sidebar entry — the read capability's own name."""
    declare()
    return (NavItem(label=NAV_LABEL, url=USERS_PATH, capability=CAPABILITY_VIEW,
                    group=NAV_GROUP, glyph=NAV_GLYPH),)


def declare() -> None:
    """Declare the page's pair: ``Admin`` only, so a manager cannot reach the account directory."""
    permissions.declare_capability(CAPABILITY_VIEW, PAGE_ROLES)
    permissions.declare_capability(CAPABILITY_WRITE, PAGE_ROLES)


def add_routes(router: APIRouter) -> APIRouter:
    """Add this page and its four writes to the shell's own router and return it."""
    declare()

    @router.get(USERS_PATH, response_class=HTMLResponse, name="page-users")
    async def _users_page(request: Request):
        # no-store: a save returns here, and the account list is the answer to that save
        return HTMLResponse(i18n.render(request, TEMPLATE, **users_context(request)),
                            headers={"Cache-Control": "no-store"})

    @router.get(ACCOUNT_PATH, response_class=HTMLResponse, name="page-users-account")
    async def _account_page(request: Request):
        return HTMLResponse(i18n.render(request, TEMPLATE, **account_context(request)),
                            headers={"Cache-Control": "no-store"})

    @router.post(ACCOUNT_SAVE_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="users-account-save")
    async def _account_save(request: Request):
        return await _save(request)

    @router.post(ACCOUNT_DELETE_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="users-account-delete")
    async def _account_delete(request: Request):
        return await _delete(request)

    @router.post(DISCORD_SAVE_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="users-discord-save")
    async def _discord_save(request: Request):
        return await _save_discord(request)

    @router.post(DISCORD_TEST_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="users-discord-test")
    async def _discord_test(request: Request):
        return await _test_discord(request)

    return router
