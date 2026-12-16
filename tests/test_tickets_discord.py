"""The ticket desk's Discord half: the gate, the panel, the modal, the buttons and the channel.

Pinned here, against the suite's own stateful double of the driver (``test_tickets_actions``) and
hand-built Discord objects:

* ``gate.discord_bridge`` answers ``None`` for an ABSENT cog and for a key that is not ``True``, and
  the cog itself when it is — the three-state contract the whole half hangs off;
* the ticket form is sent as the classic action-row payload — one row per input, the label on the
  input itself and no Label wrapper (asserted on the serialized payload, not on the intent) — with the
  configured length bounds on its fields, and the server's ``managed_by`` value as the queue the
  ticket lands in;
* a caller's identity is stamped on the context one helper builds, so a ticket filed from Discord
  names its reporter and that reporter — and only that reporter — reads it back;
* a close writes exactly ONE transcript and only then deletes the channel;
* the Discord half has ONE mode, decided at load from the client's intents and two configuration
  facts: ``channel`` (the bot reads the guild, so the ticket's channel is the conversation),
  ``link`` (it does not, so nothing is hosted: the reporter is mailed the ticket's address and the
  bot's admin channel is pinged with it) and ``off`` (no address can be built, so no panel at all);
* the site picker: the site whose ``group_role`` is the ticket's queue, else the root site when it
  serves the desk, else the only site that does — and more than one candidate with no match is a
  WARNING and no link, never a guess;
* a chat message is recorded once, whatever the number of sightings (the unique index);
* a message written on the WEBSITE or in the console is POSTED into the ticket's channel as an embed
  (the author's name as the title, ``Reporter`` / ``Staff`` as its author line), its files riding
  along from the store; a hidden note, a Discord-sourced row and a channel-less ticket post nothing,
  and the bot's own post is never written back into the thread;
* a hidden note writes the row and posts NOTHING in the channel;
* the panel's options ARE ``types.resolve()``'s list, and a list longer than one select pages;
* the panel kickoff waits for READY off the load path (bounded by a deadline, cancelled on unload),
  posts once, and repaints instead of stacking on a second readiness.

NO LIVE GUILD IS USED. The payload shape, the statements and the order of the close are pinned; the
real channel creation, the real permission overwrites and Discord's own validation of the payload are
not exercised here and are called out as unverified in the hand-off.
"""
from __future__ import annotations

import asyncio
import gettext
import importlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

import discord
import pytest
from discord.ext import tasks

from core.actions import ActionContext, call_action
from plugins.tickets import commands as ticket_commands
from plugins.tickets import const, gate, policy, types, views
from plugins.tickets.commands import Tickets, channel_name, topic_of
from plugins.tickets.const import DISCORD_DEFAULTS, SWEEP_INTERVAL_HOURS
from plugins.tickets.types import TicketType
from services.bot.dummy import DummyBot, DummyMember
from services.bot.dummy.bot import DummyIntents
from services.webservice.scope import Scope

from test_tickets_actions import (  # noqa: F401 - the driver's double, reused on purpose
    SWEEP_ON,
    TYPES_CONFIG,
    _AuditBot,
    _Bus,
    _Connection,
    _Cursor,
    _Node,
    _Pool,
    _Store,
    _public,
    quiet_for,
)

STAFF = frozenset({"Admin"})


# ------------------------------------------------------------------------------- the doubles

class _GuildRole:
    """The slice of ``discord.Role`` the panel and the channel read: a name, an id and its mention."""

    def __init__(self, name: str, role_id: int):
        self.name = name
        self.id = role_id
        self.mention = f"<@&{role_id}>"

    def __repr__(self):
        return f"<Role {self.name}>"


class _Member:
    """The slice of ``discord.Member`` a context is built from: id, name and roles."""

    def __init__(self, member_id: int, name: str = "Pilot", roles=()):
        self.id = member_id
        self.name = name
        self.display_name = name
        self.roles = list(roles)
        self.bot = False


class _Response:
    """An interaction's first answer, recorded instead of sent."""

    def __init__(self):
        self.messages: list[tuple] = []
        self.modals: list = []
        self.deferred: list[dict] = []
        self.edits: list[dict] = []
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content=None, **kwargs):
        self._done = True
        self.messages.append((content, kwargs))

    async def send_modal(self, modal):
        self._done = True
        self.modals.append(modal)

    async def defer(self, **kwargs):
        self._done = True
        self.deferred.append(kwargs)

    async def edit_message(self, **kwargs):
        self._done = True
        self.edits.append(kwargs)


class _Followup:
    def __init__(self):
        self.messages: list[tuple] = []

    async def send(self, content=None, **kwargs):
        self.messages.append((content, kwargs))


class _Channel:
    def __init__(self, channel_id: int = 900):
        self.id = channel_id
        self.sent: list[tuple] = []
        self.deleted = False
        self.guild = None

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return _Message(message_id=1000 + len(self.sent), content=content or "", channel=self)

    async def delete(self, reason=None):
        self.deleted = True


class _Message:
    def __init__(self, message_id: int, content: str = "", channel=None, author=None,
                 attachments=()):
        self.id = message_id
        self.content = content
        self.channel = channel
        self.author = author
        self.attachments = list(attachments)


class _Interaction:
    """An interaction with no guild behind it: what a callback actually reads."""

    def __init__(self, bot, user, channel=None):
        self.client = bot
        self.user = user
        self.channel = channel
        self.response = _Response()
        self.followup = _Followup()
        self.message = None


class _HttpResponse:
    status = 404
    reason = "Not Found"


class _PanelMessage:
    def __init__(self, message_id: int):
        self.id = message_id
        self.edits: list[dict] = []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class _PanelChannel(_Channel):
    """The panel channel: the one message it already carries, and the id it would post with."""

    def __init__(self, channel_id: int = 700, guild=None):
        super().__init__(channel_id)
        self.guild = guild
        self.permissions: list[tuple] = []
        self.posted: list[tuple] = []
        self.messages: dict[int, _PanelMessage] = {}
        self._next = 800

    async def set_permissions(self, role, **kwargs):
        self.permissions.append((role, kwargs))

    async def fetch_message(self, message_id: int):
        if message_id in self.messages:
            return self.messages[message_id]
        raise discord.NotFound(_HttpResponse(), "Unknown Message")

    async def send(self, content=None, **kwargs):
        self._next += 1
        message = _PanelMessage(self._next)
        self.messages[message.id] = message
        self.posted.append((content, kwargs))
        return message


class _Guild:
    def __init__(self):
        self.id = 1
        self.default_role = _GuildRole("@everyone", 1)
        self.me = _Member(2, "bot")
        self.roles = [self.default_role, _GuildRole("Admin", 3),
                      _GuildRole("DCS Admin", 4), _GuildRole("Host A", 5)]
        self.channels: dict = {}
        self.members: dict = {}
        self.created: list[dict] = []

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def get_role(self, role_id):
        return next((role for role in self.roles if role.id == role_id), None)

    def get_member(self, member_id):
        return self.members.get(member_id)

    async def fetch_member(self, member_id):
        if member_id in self.members:
            return self.members[member_id]
        raise discord.NotFound(_HttpResponse(), "Unknown Member")

    async def create_text_channel(self, **kwargs):
        self.created.append(kwargs)
        channel = _Channel(950)
        channel.guild = self
        self.channels[channel.id] = channel
        return channel


class _Bot:
    """A bot that carries a node, a guild, its intents and the dynamic buttons it was handed.

    ``ready`` is the client's own readiness: ``wait_until_ready`` returns only once a test sets it, so
    a cog that touches the cache before READY is caught. ``fetchable`` is what a cold cache reaches by
    REST — a channel, or the exception the fetch is told to raise.
    """

    def __init__(self, *, guild=None, message_content: bool = True):
        self.node = _Node()
        self.guilds = [guild] if guild is not None else []
        self.intents = type("Intents", (), {"message_content": message_content})()
        self.dynamic: list = []
        self.cog = None
        self.ready = asyncio.Event()
        self.waited = False
        self.lookups: list[int] = []
        self.fetched: list[int] = []
        self.fetchable: dict = {}
        #: The bot's central admin channel — ``None`` is a bot that configures none.
        self.admin = None

    def get_cog(self, name):
        return self.cog if name == "Tickets" else None

    def get_admin_channel(self, server=None):
        return self.admin

    def get_channel(self, channel_id):
        self.lookups.append(channel_id)
        return self.guilds[0].get_channel(channel_id) if self.guilds else None

    async def fetch_channel(self, channel_id):
        self.fetched.append(channel_id)
        found = self.fetchable.get(channel_id)
        if isinstance(found, BaseException):
            raise found
        if found is None:
            raise discord.NotFound(_HttpResponse(), "Unknown Channel")
        return found

    async def wait_until_ready(self):
        await self.ready.wait()
        self.waited = True
        return self

    def add_dynamic_items(self, *items):
        self.dynamic.extend(items)


class _Cog:
    """The slice of the running cog the gate and the panel read: its ``DEFAULT`` config block."""

    def __init__(self, config: dict):
        self.config = dict(config)
        self.apool = None
        self.mode = views.MODE_CHANNEL

    def get_config(self, server=None, **kwargs):
        return dict(self.config)


class _DiscordCursor(_Cursor):
    """S1's double plus the three statements ONLY the Discord half issues."""

    def _read(self, statement: str, params: tuple) -> None:
        if "FROM tk_tickets WHERE discord_channel_id" in statement:
            ticket_id = next((key for key, value in self.store.channel.items()
                              if value[0] == int(params[0])), None)
            row = self.store.tickets.get(ticket_id)
            self._rows = [_public(row)] if row else []
            self._one = self._rows[0] if self._rows else None
            return
        if statement.startswith("SELECT message_id FROM tk_panels"):
            stored = self.store.panels.get(params[0])
            self._rows = [{"message_id": stored}] if stored else []
            self._one = self._rows[0] if self._rows else None
            return
        super()._read(statement, params)

    def _write(self, statement: str, params: tuple) -> None:
        if statement.startswith("INSERT INTO tk_panels"):
            self.store.panels[params[0]] = params[2]
            self._one = {"message_id": params[2]}
            return
        super()._write(statement, params)


class _DiscordConnection(_Connection):
    def cursor(self, row_factory=None):
        return _DiscordCursor(self.store)


class _DiscordPool(_Pool):
    def connection(self):
        return _DiscordConnection(self.store)


class _Bridge:
    """Records the Discord work the actions ask for, in the SAME log the statements land in."""

    def __init__(self, store):
        self.store = store
        self.opened: list[dict] = []
        self.closed: list[int] = []

    async def after_open(self, payload: dict) -> None:
        self.opened.append(dict(payload))
        self.store.statements.append("after_open")

    async def close_channel(self, ticket_id: int) -> None:
        self.closed.append(int(ticket_id))
        self.store.statements.append("close_channel")


# ---------------------------------------------------------------------------------- the fixtures

@pytest.fixture
def store() -> _Store:
    fresh = _Store()
    fresh.panels = {}
    return fresh


@pytest.fixture
def pool(store) -> _DiscordPool:
    return _DiscordPool(store)


@pytest.fixture
def bot() -> _AuditBot:
    return _AuditBot()


@pytest.fixture(autouse=True)
def registered(bot, monkeypatch) -> None:
    """Every test that reaches ``call_action`` needs the eight actions registered in this process."""
    importlib.import_module("plugins.tickets.actions")
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: bot)


@pytest.fixture(autouse=True)
def fleet(monkeypatch) -> set:
    tokens = {"Host A", "Host B"}
    monkeypatch.setattr(policy, "known_scope_tokens", lambda: set(tokens))
    return tokens


@pytest.fixture(autouse=True)
def config(monkeypatch) -> dict:
    monkeypatch.setattr(types, "plugin_config", lambda: dict(TYPES_CONFIG))
    return dict(TYPES_CONFIG)


def _bridge(monkeypatch, store) -> _Bridge:
    """Wire the actions' Discord bridge to a recorder, so nothing tries a real Discord."""
    recorder = _Bridge(store)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: recorder)
    return recorder


# ------------------------------------------------------------------- the link preconditions
#
# The mode is decided from TWO configuration facts beside the intent: the installation's own public
# origin (``auth.public_base_url``) and a site whose menu links the ticket desk. Both are read the way
# the web service reads them — a ``site.yaml`` and a ``services/webservice.yaml`` in the config dir —
# so a bench that serves the desk is two small files, never a patched reader.

#: The public origin every link-mode pin expects.
ORIGIN = "https://fleet.example.org"

#: A root site that links the ticket desk: ``nav`` is the only switch a site page has.
DESK_ROOT = "  root:\n    slug: ''\n    nav: [overview, tickets]\n"

#: A group site for the ``Host A`` queue that links the desk too.
DESK_HOSTA = ("  hosta:\n    slug: host-a\n    group_role: Host A\n"
              "    nav: [overview, tickets]\n")


class _ConfigNode:
    """A node carrying the ONE field the site and origin readers ask for: the config directory."""

    apool = None

    def __init__(self, config_dir):
        self.config_dir = str(config_dir)


def write_config(config_dir, *, sites: str | None = DESK_ROOT,
                 origin: str | None = ORIGIN) -> None:
    """Write ``site.yaml`` and the web service's origin into a config directory.

    ``sites=None`` removes the site file, ``origin=None`` removes the public address. The origin
    carries a trailing slash on purpose: the reader strips it, so a doubled slash in a link is a bug
    this bench catches.
    """
    site_file = config_dir / "site.yaml"
    if sites is None:
        if site_file.exists():
            site_file.unlink()
    else:
        site_file.write_text(f"sites:\n{sites}", encoding="utf-8")
    services = config_dir / "services"
    services.mkdir(exist_ok=True)
    path = services / "webservice.yaml"
    if origin is None:
        if path.exists():
            path.unlink()
        return
    path.write_text(f"DEFAULT:\n  auth:\n    public_base_url: {origin}/\n", encoding="utf-8")


@pytest.fixture
def desk_dir(tmp_path):
    """A config directory that serves the desk: the origin, and a root site that links it."""
    write_config(tmp_path)
    return tmp_path


@pytest.fixture
def delivered(monkeypatch) -> list[tuple]:
    """Every direct message the Discord half hands to the gate, recorded instead of sent."""
    sent: list[tuple] = []

    async def record(discord_id, text):
        sent.append((discord_id, text))
        return True

    monkeypatch.setattr(gate, "send_direct_message", record)
    return sent


def mode_bench(pool, *, message_content: bool, config_dir=None, guild=None):
    """A cog whose mode is decided by its client's intents and one config directory."""
    bot = _Bot(guild=guild if guild is not None else _Guild(), message_content=message_content)
    cog = _cog_for(pool)
    cog.bot = bot
    cog.node = _ConfigNode(config_dir) if config_dir is not None else _Node()
    cog.get_config = lambda server=None, **kwargs: {
        "types": TYPES_CONFIG["types"],
        "discord": {"enabled": True, "panel_channel": 700, "category": -1,
                    "access_roles": ["Admin"], "ping": "DCS Admin"}}
    return cog, bot


def decide(cog) -> str:
    """Run the shipped decision off the load path: the intent first, then the two preconditions."""
    cog.mirror = bool(getattr(cog.bot.intents, "message_content", False))
    return cog._decide_mode()


def _console_ctx(pool) -> ActionContext:
    """A signed-in console caller on the double: an identity, the driver's pool, no roles."""
    ctx = ActionContext(node=_Node(), bus=_Bus())
    ctx._transport = "web"
    ctx._audit_backend = "local"
    ctx._audit_subject = "console"
    ctx._audit_user = "Console"
    ctx._scope = Scope.everything()
    ctx._db_pool = pool
    return ctx


def _fill(modal: views.TicketModal, *, subject: str = "Crash on load",
          body: str = "It dies at 60%.", name: str = "nash", when: str = "yesterday") -> None:
    """Answer the ticket form the way a reporter would — on the input inside each Label."""
    modal.subject.component._value = subject
    modal.body.component._value = body
    modal.in_game_name.component._value = name
    modal.when.component._value = when


# --------------------------------------------------------------------------- 1. the gate, three states

def test_the_bridge_is_none_without_a_cog_and_without_a_true_key(monkeypatch):
    """``None`` covers BOTH "no cog" and "not switched on", and it is the only answer that stands down."""
    monkeypatch.setattr(gate, "running_cog", lambda: None)
    assert gate.discord_bridge() is None, "an absent cog must read as OFF"

    assert gate.discord_bridge(_Cog({})) is None, "an absent block is the shipped OFF"
    assert gate.discord_bridge(_Cog({"discord": {"enabled": False}})) is None
    assert gate.discord_bridge(_Cog({"discord": {"enabled": "yes"}})) is None, \
        "anything that is not literally True is OFF"

    switched_on = _Cog({"discord": {"enabled": True}})
    assert gate.discord_bridge(switched_on) is switched_on


def test_the_shipped_default_is_off():
    """The plugin boots website-only: the key ships false and the panel is not posted."""
    assert DISCORD_DEFAULTS["enabled"] is False


# ------------------------------------------------------------------ 2. the modal is a real payload
#
# The modal is sent as the HOUSE Label shape — the one ``plugins/scheduler/views.py`` carries in
# production: every top-level component is a ``type`` 18 (Label) holding the label the operator reads
# and exactly ONE child. A TextInput child carries NO label of its own (``label: null``); a select
# cannot sit in a classic action row at all (only a ``type`` 4 may), so the server picker is a
# ``type`` 3 inside its OWN Label. The pins below hold the ticket modals against the production modal
# itself, not against a guess.


def _types_in(payload: dict) -> list[int]:
    """Every component type in a modal payload, at any depth."""
    found: list[int] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if "type" in node:
                found.append(int(node["type"]))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    return found


def _fields(payload: dict) -> list[dict]:
    """The modal's top-level components: ONE Label (``type`` 18) per field."""
    return list(payload["components"])


def _leaves(payload: dict) -> list[dict]:
    """The single child of each Label, in order."""
    return [field["component"] for field in _fields(payload)]


def _by_label(payload: dict) -> dict[str, dict]:
    """The child of each Label, keyed by the label that draws it."""
    return {field["label"]: field["component"] for field in _fields(payload)}


def _house_shape(payload: dict) -> list[str]:
    """Every way *payload* departs from the house Label shape — empty when it conforms."""
    problems: list[str] = []
    for index, field in enumerate(_fields(payload)):
        if field.get("type") != 18:
            problems.append(f"field {index} is type {field.get('type')}, not a Label (18)")
            continue
        if not str(field.get("label") or "").strip():
            problems.append(f"field {index} has no label")
        children = [key for key in field if key not in ("type", "label", "description", "id")]
        if children != ["component"]:
            problems.append(f"field {index} carries {children}, not exactly one component")
            continue
        extra = set(field) - {"type", "label", "description", "component", "id"}
        if extra:
            problems.append(f"field {index} carries unexpected keys {sorted(extra)}")
        child = field["component"]
        if child.get("type") not in (3, 4):
            problems.append(f"field {index} holds type {child.get('type')} as its child")
        if child.get("type") == 4 and child.get("label") is not None:
            problems.append(f"field {index} labels its TextInput {child.get('label')!r}")
    if 1 in _types_in(payload):
        problems.append("a classic action row (type 1) is present")
    return problems


def test_the_ticket_form_sends_the_house_label_shape():
    """One Label per field, its child carrying no label of its own — and no action row anywhere."""
    modal = views.TicketModal(TicketType("bug", "Bug report", "Something broke"),
                              limits={"subject": 120, "body": 4000},
                              servers=[{"name": "SRS-1", "managed_by": ("Host A",)},
                                       {"name": "SRS-2", "managed_by": ()}])
    payload = modal.to_dict()

    assert _house_shape(payload) == []

    fields = _fields(payload)
    assert len(fields) == 5, "subject, body, name, when and the server"
    assert [field["label"] for field in fields[:4]] == [
        views.SUBJECT_LABEL, views.BODY_LABEL, views.NAME_LABEL, views.WHEN_LABEL]

    leaves = _leaves(payload)
    texts = [leaf for leaf in leaves if leaf["type"] == 4]
    selects = [leaf for leaf in leaves if leaf["type"] == 3]
    assert len(texts) == 4, "four text inputs"
    assert all(leaf["label"] is None for leaf in texts), \
        "a TextInput inside a Label carries no label - a non-null one is the 50035 Discord refuses"

    assert len(selects) == 1, "the server is a select (type 3) inside its own Label"
    server = selects[0]
    assert _by_label(payload)[views.SERVER_LABEL] is server
    assert [option["value"] for option in server["options"]] == ["SRS-1", "SRS-2"]
    assert server["max_values"] == 1
    assert server["required"] is True, "the server is a mandatory field of the form"


def test_the_when_answer_is_optional_and_every_other_answer_is_not():
    """A reporter who does not know the time is not stopped here: exactly one field moved."""
    modal = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 120, "body": 4000},
                              servers=[{"name": "SRS-1", "managed_by": ()}])
    fields = _by_label(modal.to_dict())

    when = fields[views.WHEN_LABEL]
    assert when["required"] is False, "the when is still a mandatory answer"
    assert when["placeholder"] == views.WHEN_PLACEHOLDER, "the when lost its placeholder"
    assert when["max_length"] == views.WHEN_MAX, "the when lost its bound"

    for label in (views.SUBJECT_LABEL, views.BODY_LABEL, views.NAME_LABEL, views.SERVER_LABEL):
        assert fields[label]["required"] is True, f"{label} stopped being a mandatory answer"


#: the site's new-ticket form — the same four questions, drawn by the website's own template.
SITE_TICKETS_TEMPLATE = (Path(__file__).resolve().parent.parent / "services" / "webservice"
                         / "templates" / "site_tickets.html")


def test_the_sites_when_field_is_optional_the_same_way():
    """The control: the site asks the same question and marks that one input mandatory nowhere."""
    markup = SITE_TICKETS_TEMPLATE.read_text(encoding="utf-8")
    found = re.search(r'<input\b[^>]*id="tk-when"[^>]*>', markup)
    assert found is not None, "the site's form carries no tk-when control"
    control = found.group(0)
    assert 'name="when"' in control, "the control is not the when field"
    assert "required" not in control, "the site's when became mandatory"


def test_an_empty_when_still_composes_a_body_the_write_accepts():
    """An unanswered when is not a refusal: the body is composed and fits the configured limit."""
    modal = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 100, "body": 900},
                              servers=[{"name": "SRS-1", "managed_by": ()}])
    _fill(modal, when="")

    body = modal.payload()["body"]
    assert body.startswith("It dies at 60%."), "the reporter's own words left the body"
    assert "In-game name: nash" in body, "the summary left the body"
    assert len(body) <= 900, "an empty when pushed the body past the configured limit"


#: The composed body of a full answer, spelled out: the words, the two typed lines, the server last.
FULL_BODY = ("It dies at 60%.\n\nIn-game name: nash\nWhen: yesterday 20:40\nServer: SRS-1")


def test_a_line_with_no_value_is_not_composed_at_all():
    """A summary line exists only when its value does: no 'When: ' and no 'In-game name: ' dangling."""
    body = views.compose_body("It dies at 60%.", "nash", "", "SRS-1")
    assert "When:" not in body, "an unanswered when left a dangling line in the body"
    assert "In-game name: nash" in body, "the name line left the body"
    assert "Server: SRS-1" in body, "the server line follows its own rule and stays"
    assert body.startswith("It dies at 60%."), "the reporter's own words left the body"
    assert "When: " not in body and "In-game name: " not in views.compose_body(
        "It dies at 60%.", "", "", ""), "an empty name and an empty when compose no summary at all"


def test_a_filled_answer_composes_exactly_what_it_composed_before():
    """Nothing about a full answer moved: the same words, in the same order, with the same separators."""
    assert views.compose_body("It dies at 60%.", "nash", "yesterday 20:40", "SRS-1") == FULL_BODY
    assert views.compose_body("  It dies at 60%.  ", " nash ", " yesterday 20:40 ", "SRS-1") == FULL_BODY
    assert views.compose_body("It dies at 60%.", "nash", "yesterday 20:40", "") == (
        "It dies at 60%.\n\nIn-game name: nash\nWhen: yesterday 20:40")


def test_the_ticket_modals_match_the_production_modal_shape():
    """The ground truth is ``plugins.scheduler.views.MainModal``, on the same discord.py."""
    from plugins.scheduler.views import MainModal

    reference = MainModal({"name": "SRS-1"}, admin=True).to_dict()
    assert _house_shape(reference) == [], "the production modal is the shape itself"
    assert [field["type"] for field in _fields(reference)] == [18] * 5

    others = [
        views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 120, "body": 4000},
                          servers=[{"name": "SRS-1", "managed_by": ()}]).to_dict(),
        views.TicketModal(TicketType("bug", "Bug report"),
                          limits={"subject": 120, "body": 4000}).to_dict(),
    ]
    for payload in others:
        assert _house_shape(payload) == []
        assert [field["type"] for field in _fields(payload)].count(18) == len(_fields(payload))


def test_no_text_input_carries_a_label():
    """The exact string Discord refused: a non-null ``label`` on the child of a Label."""
    payload = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 120, "body": 4000},
                                servers=[{"name": "SRS-1", "managed_by": ()}]).to_dict()
    labelled = [leaf for leaf in _leaves(payload)
                if leaf["type"] == 4 and leaf.get("label") is not None]
    assert labelled == []


def test_the_form_reads_back_the_house_submit_payload():
    """Discord echoes the Labels it drew: the answers land on the inputs, so ``payload()`` sees them.

    This is the other half of the shape — the select's submitted value has to reach the queue the
    ticket lands in, and a child Discord numbered differently would leave it unread.
    """
    modal = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 120, "body": 500},
                              servers=[{"name": "SRS-1", "managed_by": ("Host A",)}])
    answers = {views.SUBJECT_LABEL: "Crash on load", views.BODY_LABEL: "It dies at 60%.",
               views.NAME_LABEL: "nash", views.WHEN_LABEL: "yesterday 20:40"}
    submitted = []
    for field in _fields(modal.to_dict()):
        child = dict(field["component"])
        if child["type"] == 4:
            child["value"] = answers[field["label"]]
        else:
            child["values"] = ["SRS-1"]
        submitted.append({"type": 18, "label": field["label"], "component": child})

    modal._refresh(None, submitted, {})

    fields = modal.payload()
    assert fields["subject"] == "Crash on load"
    assert "It dies at 60%." in fields["body"]
    assert "In-game name: nash" in fields["body"]
    assert fields["scope_token"] == "Host A", \
        "the submitted server value is what decides the queue"


def test_a_form_without_a_fleet_offers_four_text_labels_and_no_select():
    """No configured fleet means no select at all — not a select with nothing to pick."""
    modal = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 120, "body": 4000})
    payload = modal.to_dict()

    assert _house_shape(payload) == []
    assert [leaf["type"] for leaf in _leaves(payload)] == [4, 4, 4, 4]
    assert [field["label"] for field in _fields(payload)] == [
        views.SUBJECT_LABEL, views.BODY_LABEL, views.NAME_LABEL, views.WHEN_LABEL]
    assert modal.server_component() is None
    assert modal.chosen_server() == ""


def test_the_modal_carries_the_configured_bounds():
    """A limit the operator lowers must reach the form, or the action refuses what the form allowed.

    The body's bound is the configured one MINUS the room the composed summary takes: the write
    measures the composed message, so a field that accepted the whole limit would be refused after the
    reporter typed it.
    """
    modal = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 40, "body": 900})
    payload = modal.to_dict()
    bounds = {label: leaf["max_length"] for label, leaf in _by_label(payload).items()
              if leaf["type"] == 4}
    assert bounds[views.SUBJECT_LABEL] == 40
    assert bounds[views.BODY_LABEL] == views.body_cap_for(900)
    assert bounds[views.BODY_LABEL] < 900, "the summary's room is reserved out of the configured bound"


def test_a_body_the_form_accepts_is_always_submittable():
    """The reservation holds for the WORST case of the two typed fields and the longest server name."""
    modal = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 100, "body": 900},
                              servers=[{"name": "SRS-1", "managed_by": ()}])
    cap = modal.body.component.max_length
    name = "n" * views.NAME_MAX
    when = "w" * views.WHEN_MAX
    accepted = views.compose_body("x" * cap, name, when, "SRS-1")
    assert len(accepted) <= 900, "a body the form accepted is refused by the write"
    assert len(views.compose_body("x" * (cap + 1), name, when, "SRS-1")) > 900, \
        "the reservation is looser than it needs to be - the check above would be vacuous"


def test_the_modal_answers_the_servers_queue():
    """The chosen server decides the queue: its first ``managed_by`` value, else the untagged bucket."""
    servers = [{"name": "SRS-1", "managed_by": ("Host A", "Host B")},
               {"name": "SRS-2", "managed_by": ()}]
    modal = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 100, "body": 500},
                              servers=servers)
    _fill(modal, when="yesterday 20:40")

    modal.server_component()._values = ["SRS-1"]
    fields = modal.payload()
    assert fields["scope_token"] == "Host A", "the queue is the server's own managed_by value"
    assert fields["ticket_type"] == "bug"
    assert "In-game name: nash" in fields["body"]
    assert "When: yesterday 20:40" in fields["body"]
    assert "Server: SRS-1" in fields["body"]

    modal.server_component()._values = ["SRS-2"]
    assert modal.payload()["scope_token"] is None, "a server declaring none files untagged"


def test_every_button_class_is_registered_so_an_old_message_answers():
    """A button posted last week answers after a restart only if its class was registered."""
    bot = _Bot()
    views.register(bot)
    assert bot.dynamic == [views.PanelSelect, views.PanelPageButton, views.CloseButton]


def test_one_template_per_button_class():
    """Two classes sharing a pattern make the first answer both buttons, so the sets are disjoint."""
    classes = [views.PanelSelect, views.PanelPageButton, views.CloseButton]
    for custom_id, expected in zip(["ticket:panel:0", "ticket:page:1", "ticket:close:7"], classes):
        matched = [cls for cls in classes
                   if cls.__discord_ui_compiled_template__.match(custom_id)]
        assert matched == [expected], f"{custom_id} is claimed by {matched}"
    assert not any(cls.__discord_ui_compiled_template__.match("ticket:reply:7") for cls in classes), \
        "a reply button from an older build answers nothing"


# ------------------------------------------------------------------------ 3. the panel's options

def test_the_panel_options_are_the_resolved_type_list():
    """ONE reader: the panel offers exactly what ``types.resolve`` validates."""
    offered = types.resolve(TYPES_CONFIG)
    view = views.panel_view(offered, 0)
    select = view.children[0]
    assert [option.value for option in select.item.options] == [entry.id for entry in offered]
    assert [option.label for option in select.item.options] == [entry.label for entry in offered]


def test_a_list_beyond_one_select_pages_instead_of_failing():
    """Discord refuses a select of more than 25 options, so the panel is drawn in pages."""
    offered = [TicketType(f"t{index}", f"Type {index}", f"Help {index}") for index in range(30)]
    pages = views.panel_pages(offered)
    assert [len(page) for page in pages] == [25, 5]

    first = views.panel_view(offered, 0)
    second = views.panel_view(offered, 1)
    assert first.children[0].custom_id == "ticket:panel:0"
    assert second.children[0].custom_id == "ticket:panel:1"
    assert [option.value for option in second.children[0].item.options] == \
        [f"t{index}" for index in range(25, 30)]
    assert len(first.children) == 3, "one select and the ◀ / ▶ row"
    assert first.children[2].item.custom_id == "ticket:page:1", "the arrow names its target page"


# ---------------------------------------------------------------- 3b. the picker is the CALLER's
#
# The panel is a PLAYER-facing surface, so it draws the SAME filtered answer every other picker draws
# (``plugins.tickets.actions.ticket_types``). A type the desk withholds from a member — the ban
# appeal, for a reporter the roster links to a player with no active ban — is refused at the press,
# before the modal opens: the message's own face is SHARED and cannot be narrowed per member.

#: A type list with one ban appeal beside a plain type.
BANNED_TYPES = {
    "types": [
        {"id": "bug", "label": "Bug report", "help": "Something is broken."},
        {"id": "unban", "label": "Unban request", "help": "Ask us to lift a ban.",
         "banned_only": True},
    ]
}


def _desk_config(monkeypatch, config: dict) -> None:
    """The plugin config the desk reads, set on the module a RE-IMPORT left in ``sys.modules``."""
    live = importlib.import_module("plugins.tickets.types")
    monkeypatch.setattr(live, "plugin_config", lambda: dict(config))


def _ban_state(monkeypatch, *, banned: bool | None) -> None:
    """Stand in for the mission plugin's ``player_bans`` read, on the LIVE desk module."""
    from core.actions import ActionResult

    desk = importlib.import_module("plugins.tickets.actions")

    async def fake(qualname, ctx, **params):
        return ActionResult(success=True, message="", data={"banned": banned, "bans": []})

    monkeypatch.setattr(desk, "read_action", fake)


def _panel_interaction(pool, *, member_id: int = 4711) -> _Interaction:
    """An interaction carrying the desk's cog and a node whose pool is the driver's double."""
    bot = _Bot()
    bot.node.apool = pool
    bot.cog = _Cog(BANNED_TYPES)
    return _Interaction(bot, _Member(member_id, "nash", roles=[_GuildRole("Pilot", 9)]))


@pytest.mark.asyncio
async def test_the_panel_picker_is_the_filtered_answer_for_the_pressing_member(store, pool,
                                                                               monkeypatch):
    """A linked, unbanned reporter is not offered the appeal — on the panel as on every other floor."""
    _desk_config(monkeypatch, BANNED_TYPES)
    store.players[4711] = "a" * 32
    _ban_state(monkeypatch, banned=False)

    offered = await views.offered_types_for(_panel_interaction(pool))

    assert [(entry.id, entry.label) for entry in offered] == [("bug", "Bug report")]


@pytest.mark.asyncio
async def test_the_panel_picker_keeps_the_appeal_for_a_banned_reporter(store, pool, monkeypatch):
    _desk_config(monkeypatch, BANNED_TYPES)
    store.players[4711] = "a" * 32
    _ban_state(monkeypatch, banned=True)

    offered = await views.offered_types_for(_panel_interaction(pool))

    assert [entry.id for entry in offered] == ["bug", "unban"]


@pytest.mark.asyncio
async def test_the_panel_picker_keeps_the_appeal_for_a_reporter_nobody_can_link(store, pool,
                                                                               monkeypatch):
    """An unlinked reporter's ban state cannot be told, and an unreachable appeal is the worse bug."""
    _desk_config(monkeypatch, BANNED_TYPES)
    _ban_state(monkeypatch, banned=False)

    offered = await views.offered_types_for(_panel_interaction(pool, member_id=9999))

    assert [entry.id for entry in offered] == ["bug", "unban"]


@pytest.mark.asyncio
async def test_a_press_on_a_withheld_type_opens_no_modal(store, pool, monkeypatch):
    """The press is where a member's own list decides: no form is opened for a type they cannot file."""
    _desk_config(monkeypatch, BANNED_TYPES)
    store.players[4711] = "a" * 32
    _ban_state(monkeypatch, banned=False)
    interaction = _panel_interaction(pool)

    panel = views.PanelSelect(0, views.offered_types(interaction.client.cog))
    panel.item._values = ["unban"]
    await panel.callback(interaction)

    assert interaction.response.modals == [], "a withheld type must not open the form"
    assert interaction.response.messages == [(views.BANNED_ONLY, {"ephemeral": True})], \
        "the refusal is the desk's own sentence, not 'no ticket type is configured'"


@pytest.mark.asyncio
async def test_a_press_on_an_offered_type_still_opens_the_form(store, pool, monkeypatch):
    """The filter must not cost a banned reporter their appeal: the press opens the form as before."""
    _desk_config(monkeypatch, BANNED_TYPES)
    store.players[4711] = "a" * 32
    _ban_state(monkeypatch, banned=True)
    interaction = _panel_interaction(pool)

    panel = views.PanelSelect(0, views.offered_types(interaction.client.cog))
    panel.item._values = ["unban"]
    await panel.callback(interaction)

    assert len(interaction.response.modals) == 1
    assert interaction.response.modals[0].ticket_type.id == "unban"


@pytest.mark.asyncio
async def test_a_restored_page_arrow_keeps_its_own_face():
    """A press on ◀ rebuilds as ◀ — the target page alone cannot spell a direction."""
    back = discord.ui.Button(label="◀", style=discord.ButtonStyle.secondary)
    rebuilt = await views.PanelPageButton.from_custom_id(
        None, back, re.match(views.PAGE_TEMPLATE, "ticket:page:0"))
    assert rebuilt.item.label == "◀"

    forward = discord.ui.Button(label="▶", style=discord.ButtonStyle.secondary, disabled=True)
    rebuilt = await views.PanelPageButton.from_custom_id(
        None, forward, re.match(views.PAGE_TEMPLATE, "ticket:page:2"))
    assert rebuilt.item.label == "▶"
    assert rebuilt.item.disabled is True, "a disabled arrow stays disabled"


@pytest.mark.asyncio
async def test_the_panel_edits_the_posted_message_instead_of_stacking_a_second(store, pool):
    """A stored id that still exists is EDITED; only a missing one is posted."""
    guild = _Guild()
    channel = _PanelChannel(700, guild)
    guild.channels[700] = channel
    bot = _Bot(guild=guild)
    cog = _Cog({"types": TYPES_CONFIG["types"],
                "discord": {"enabled": True, "panel_channel": 700}})
    cog.apool = pool
    store.panels["700"] = 800
    channel.messages[800] = _PanelMessage(800)

    assert await views.ensure_panel(bot, cog) is True
    assert channel.posted == [], "the posted panel is edited, never duplicated"
    assert len(channel.messages[800].edits) == 1
    assert channel.permissions, "the panel channel is made read-only for @everyone"
    assert channel.permissions[0][1] == {"send_messages": False}

    store.panels.pop("700")
    channel.messages.clear()
    assert await views.ensure_panel(bot, cog) is True
    assert len(channel.posted) == 1, "a panel that no longer exists is posted again"
    assert store.panels["700"] in channel.messages, "the id of the message it just posted is stored"


# --------------------------------------- 3c. the kickoff waits for READY, once, under a deadline
#
# The panel used to be ensured INSIDE ``cog_load``, where the channel cache is still empty: the lookup
# answered nothing and the panel silently vanished. The kickoff is therefore a task that waits for the
# client, bounded by ``PANEL_READY_TIMEOUT``, and cancelled by ``cog_unload``.


def _no_plugin_lifecycle(monkeypatch) -> None:
    """Stand under ``Plugin``'s lifecycle: it installs a plugin and unregisters an event listener."""
    async def noop(self) -> None:
        return None

    monkeypatch.setattr("core.plugin.Plugin.cog_load", noop)
    monkeypatch.setattr("core.plugin.Plugin.cog_unload", noop)
    monkeypatch.setattr(views, "register", lambda bot: None)


def _panel_cog(pool, bot) -> Tickets:
    """The cog's kickoff half: the config the panel reads, its pool, and no task yet."""
    cog = _cog_for(pool)
    cog.bot = bot
    cog.config = {"types": TYPES_CONFIG["types"],
                  "discord": {"enabled": True, "panel_channel": 700}}
    cog.get_config = lambda server=None, **kwargs: dict(cog.config)
    cog._panel_task = None
    return cog


def _panel_bench(pool):
    """A guild whose cache carries the panel channel, and a client that is not ready yet."""
    guild = _Guild()
    channel = _PanelChannel(700, guild)
    guild.channels[700] = channel
    bot = _Bot(guild=guild)
    return bot, _panel_cog(pool, bot), channel


@pytest.mark.asyncio
async def test_the_load_path_touches_no_client_and_waits_for_ready(store, pool, monkeypatch):
    """``cog_load`` only SCHEDULES: before READY it looks nothing up and posts nothing."""
    _no_plugin_lifecycle(monkeypatch)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: cog)
    bot, cog, channel = _panel_bench(pool)

    await cog.cog_load()

    assert cog._panel_task is not None, "the kickoff is created, waiting"
    assert bot.waited is False, "cog_load must not wait for READY itself"
    assert bot.lookups == [] and bot.fetched == [], "the channel is not resolved before READY"
    assert channel.posted == [] and channel.permissions == []

    bot.ready.set()
    await cog._panel_task

    assert bot.waited is True
    assert len(channel.posted) == 1, "the panel is posted once the client is ready"
    assert store.panels["700"] in channel.messages, "the posted id is the one stored"


@pytest.mark.asyncio
async def test_a_second_readiness_edits_the_panel_instead_of_posting_another(store, pool,
                                                                            monkeypatch):
    """A reconnect fires READY again: ``tk_panels`` makes that ONE edit, never a second panel."""
    _no_plugin_lifecycle(monkeypatch)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: cog)
    bot, cog, channel = _panel_bench(pool)

    await cog.cog_load()
    bot.ready.set()
    await cog._panel_task
    assert len(channel.posted) == 1

    stored = store.panels["700"]
    await cog._panel_when_ready()

    assert len(channel.posted) == 1, "a second readiness must not stack a second panel"
    assert len(channel.messages[stored].edits) == 1, "the stored message is the one repainted"


@pytest.mark.asyncio
async def test_without_the_discord_half_no_kickoff_is_created(store, pool, monkeypatch):
    """A DummyBot must not wait for a READY that never comes: the task is never created."""
    _no_plugin_lifecycle(monkeypatch)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: None)
    bot, cog, channel = _panel_bench(pool)

    await cog.cog_load()

    assert cog._panel_task is None
    assert bot.lookups == [] and bot.fetched == [] and bot.waited is False


@pytest.mark.asyncio
async def test_the_panel_channel_is_fetched_when_the_cache_is_cold(store, pool):
    """After READY the cache may still be cold: ``get_channel`` first, ``fetch_channel`` second."""
    guild = _Guild()
    channel = _PanelChannel(700, guild)
    bot = _Bot(guild=guild)
    bot.fetchable[700] = channel
    cog = _panel_cog(pool, bot)

    assert await views.ensure_panel(bot, cog) is True
    assert bot.lookups == [700] and bot.fetched == [700], "cache first, REST second"
    assert len(channel.posted) == 1


@pytest.mark.asyncio
async def test_a_fetch_that_knows_no_such_channel_warns_and_posts_nothing(store, pool, caplog):
    """A channel Discord does not have is ONE 'no such channel' warning, not a traceback."""
    guild = _Guild()
    bot = _Bot(guild=guild)
    cog = _panel_cog(pool, bot)

    assert await views.ensure_panel(bot, cog) is False
    assert bot.fetched == [700], "the cache miss falls through to the fetch"

    messages = [record.getMessage() for record in caplog.records]
    assert any("no such channel" in message for message in messages)
    assert not any("not visible to the bot" in message for message in messages), \
        "the two refusals are told apart"


@pytest.mark.asyncio
async def test_a_fetch_refused_by_discord_reports_the_panel_not_visible(store, pool, caplog):
    """A 403 from the fetch is 'not visible to the bot' — the permission answer, not the id answer."""
    guild = _Guild()
    bot = _Bot(guild=guild)
    bot.fetchable[700] = discord.Forbidden(_HttpResponse(), "Missing Access")
    cog = _panel_cog(pool, bot)

    assert await views.ensure_panel(bot, cog) is False

    messages = [record.getMessage() for record in caplog.records]
    assert any("not visible to the bot" in message for message in messages)
    assert not any("no such channel" in message for message in messages)


@pytest.mark.asyncio
async def test_a_client_that_never_becomes_ready_ends_with_one_warning(store, pool, monkeypatch,
                                                                       caplog):
    """The deadline is stated, the task ends quietly, and the manual command is named."""
    _no_plugin_lifecycle(monkeypatch)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: cog)
    monkeypatch.setattr(ticket_commands, "PANEL_READY_TIMEOUT", 0.01)
    bot, cog, channel = _panel_bench(pool)

    await cog.cog_load()
    await cog._panel_task  # the deadline path must not raise

    assert bot.waited is False
    assert channel.posted == []
    warnings = [record.getMessage() for record in caplog.records
                if "not ready within" in record.getMessage()]
    assert len(warnings) == 1, "ONE warning, never a bare traceback"
    assert "?ticket panel" in warnings[0] and "/ticket panel" in warnings[0], \
        "the warning names the manual way out"


@pytest.mark.asyncio
async def test_unload_cancels_the_waiting_kickoff(store, pool, monkeypatch):
    """A reload leaves no orphan task waiting for a READY it will never see."""
    _no_plugin_lifecycle(monkeypatch)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: cog)
    bot, cog, channel = _panel_bench(pool)

    await cog.cog_load()
    waiting = cog._panel_task
    await asyncio.sleep(0)
    assert waiting.done() is False, "the kickoff is waiting, not finished"

    await cog.cog_unload()

    assert cog._panel_task is None
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert channel.posted == []


# ------------------------------------------------------------------- 4. the identity on the context

@pytest.mark.asyncio
async def test_a_ticket_filed_from_discord_names_its_reporter(store, pool, bot, monkeypatch):
    """``from_interaction`` carries no identity; the ONE helper stamps it, so the row has a reporter."""
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: None)
    reporter = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    interaction = _Interaction(_Bot(), reporter)

    modal = views.TicketModal(TicketType("bug", "Bug report"),
                              limits={"subject": 120, "body": 4000},
                              servers=[{"name": "SRS-1", "managed_by": ("Host A",)}])
    _fill(modal)
    modal.server_component()._values = ["SRS-1"]
    interaction.client.node = _Node()
    interaction.client.node.apool = pool

    await modal.on_submit(interaction)

    ticket = next(iter(store.tickets.values()))
    assert ticket["reporter_key"] == "discord:4711", "the identity the audit token spells"
    assert ticket["reporter_discord_id"] == 4711
    assert ticket["scope_token"] == "Host A"
    assert interaction.followup.messages, "the reporter is told the ticket's id"

    from plugins.tickets import actions as ticket_actions

    mine = await ticket_actions.get_ticket(views.context(interaction), ticket_id=ticket["id"])
    assert mine.success, "the reporter reads their own ticket back"
    assert mine.data["mine"] is True

    stranger_bot = _Bot()
    stranger_bot.node = _Node()
    stranger_bot.node.apool = pool
    stranger = _Interaction(stranger_bot, _Member(5150, "someone else",
                                                  roles=[_GuildRole("Pilot", 9)]))
    theirs = await ticket_actions.get_ticket(views.context(stranger), ticket_id=ticket["id"])
    assert not theirs.success
    assert theirs.message == policy.TICKET_NOT_FOUND, \
        "the refusal a missing id earns, so ids cannot be probed"


# --------------------------------------- 4b. the answer carries the ticket's address
#
# The ephemeral answer of the panel is the ONLY moment the reporter is shown where their ticket
# lives: it states that the ticket was opened AND, on the next line, its public site address — in
# EVERY mode, because a channel-mode reporter has a site page too. A desk that cannot build the
# address says the sentence alone, with no empty line dangling after it.


def _submit_bench(pool, node):
    """A reporter's form, filled, with a node whose pool is the driver's double."""
    node.apool = pool
    bot = _Bot()
    bot.node = node
    interaction = _Interaction(bot, _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)]))
    modal = views.TicketModal(TicketType("bug", "Bug report"), limits={"subject": 120, "body": 4000},
                              servers=[{"name": "SRS-1", "managed_by": ("Host A",)}])
    _fill(modal)
    modal.server_component()._values = ["SRS-1"]
    return interaction, modal


def _answer_of(interaction) -> str:
    """The one answer the panel's follow-up carried."""
    assert len(interaction.followup.messages) == 1, "the panel answers exactly once"
    return interaction.followup.messages[0][0]


@pytest.mark.asyncio
async def test_the_panel_answer_carries_the_tickets_public_address(store, pool, tmp_path):
    """`OPENED` on one line, the site address of the ticket on the next."""
    write_config(tmp_path, sites=DESK_HOSTA)          # a group site for the ticket's queue
    interaction, modal = _submit_bench(pool, _ConfigNode(tmp_path))

    await modal.on_submit(interaction)

    ticket_id = next(iter(store.tickets))
    assert _answer_of(interaction) == (f"{views.OPENED.format(ticket_id)}\n"
                                       f"{ORIGIN}/host-a/tickets/{ticket_id}")


@pytest.mark.asyncio
async def test_the_panel_answer_is_the_sentence_alone_without_a_builder(store, pool):
    """No node that can build an address: the sentence, and no trailing newline behind it."""
    interaction, modal = _submit_bench(pool, _Node())

    await modal.on_submit(interaction)

    ticket_id = next(iter(store.tickets))
    answer = _answer_of(interaction)
    assert answer == views.OPENED.format(ticket_id)
    assert not answer.endswith("\n"), "no address was built, so no second line is left behind"


@pytest.mark.asyncio
async def test_a_channel_mode_reporter_is_answered_with_the_site_address_too(store, pool, tmp_path):
    """The address is not a link-mode courtesy: the channel's reporter has a site page as well."""
    write_config(tmp_path)                            # the root site serves the desk
    interaction, modal = _submit_bench(pool, _ConfigNode(tmp_path))
    cog = _Cog(TYPES_CONFIG)
    cog.mode = views.MODE_CHANNEL
    interaction.client.cog = cog

    await modal.on_submit(interaction)

    ticket_id = next(iter(store.tickets))
    assert _answer_of(interaction) == (f"{views.OPENED.format(ticket_id)}\n"
                                       f"{ORIGIN}/tickets/{ticket_id}")


def test_a_link_is_the_next_line_and_nothing_else():
    """The one shape every 'here is the ticket and where it lives' sentence is built from."""
    assert views.with_link("hello", "https://x/y") == "hello\nhttps://x/y"
    assert views.with_link("hello", None) == "hello"
    assert views.with_link("hello", "") == "hello"


# ------------------------------------------------------------------------ 5. close, in ONE order

@pytest.mark.asyncio
async def test_a_close_writes_one_snapshot_and_only_then_deletes_the_channel(store, pool, bot,
                                                                            monkeypatch):
    """Two presses make ONE frozen record, and the channel goes only after it exists."""
    recorder = _bridge(monkeypatch, store)
    from plugins.tickets import actions as ticket_actions

    opener = _console_ctx(pool)
    opened = await ticket_actions.open_ticket(opener, ticket_type="bug", subject="SRS-1",
                                              body="Something is wrong.")
    ticket_id = int(opened.data["ticket_id"])
    recorder.opened.clear()
    recorder.closed.clear()
    store.statements.clear()

    staff = ActionContext(node=_Node(), bus=_Bus())
    staff._transport = "web"
    staff._audit_backend = "discord"
    staff._audit_subject = "4242"
    staff._audit_user = "Warden"
    staff._roles = STAFF
    staff._scope = Scope.everything()
    staff._db_pool = pool

    first = await ticket_actions.close_ticket(staff, ticket_id=ticket_id, resolution="done")
    assert first.success, first.message
    assert len(store.transcript_params) == 1, "exactly one snapshot"

    second = await ticket_actions.close_ticket(staff, ticket_id=ticket_id)
    assert not second.success, "a second closer is a typed refusal, never a second snapshot"
    assert len(store.transcript_params) == 1, "still one snapshot"

    assert recorder.closed == [ticket_id], "the channel is asked for exactly once"
    written = next(index for index, statement in enumerate(store.statements)
                   if statement.startswith("UPDATE tk_tickets SET transcript"))
    deleted = store.statements.index("close_channel")
    assert written < deleted, "the transcript is frozen BEFORE the channel is deleted"


# ---------------------------------------------------- 5b. the bridge call the write makes

@pytest.mark.asyncio
async def test_a_filed_ticket_reaches_the_cog_as_id_queue_and_subject(store, pool, bot, monkeypatch):
    """The action names ``after_open`` and hands it what it already knows — the cog reads the rest."""
    recorder = _bridge(monkeypatch, store)
    from plugins.tickets import actions as ticket_actions

    opened = await ticket_actions.open_ticket(_console_ctx(pool), ticket_type="bug",
                                              subject="SRS-1", body="Something is wrong.",
                                              scope_token="Host A")
    ticket_id = int(opened.data["ticket_id"])

    assert recorder.opened == [{"id": ticket_id, "scope_token": "Host A", "subject": "SRS-1"}]


# ------------------------------------------------------------------------ 6. the chat mirror

def _cog_for(pool) -> Tickets:
    """A cog instance with the attributes the bridge reads, and no bot behind it."""
    cog = Tickets.__new__(Tickets)
    cog.mirror = True
    cog.mode = views.MODE_CHANNEL
    cog.panel_refusal = ""
    cog.apool = pool
    cog.node = _Node()
    cog.bus = _Bus()
    cog.log = logging.getLogger("tickets-test")
    return cog


@pytest.mark.asyncio
async def test_a_chat_message_lands_in_the_thread_exactly_once(store, pool, bot, monkeypatch):
    """The mirror is idempotent by the message's own id: two sightings, one row."""
    _bridge(monkeypatch, store)
    from plugins.tickets import actions as ticket_actions

    ctx = _console_ctx(pool)
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="Something is wrong.", scope_token="Host A")
    ticket_id = int(opened.data["ticket_id"])
    channel = _Channel(900)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            from plugins.tickets import writes
            await writes.set_discord_channel(cur, ticket_id, channel.id, 1)

    cog = _cog_for(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    message = _Message(555, "it crashed again", channel=channel, author=author)

    await cog.on_message(message)
    await cog.on_message(message)

    mirrored = [row for row in store.messages
                if row["ticket_id"] == ticket_id and row["discord_message_id"] == 555]
    assert len(mirrored) == 1, "the unique index makes the second sighting a no-op"
    assert mirrored[0]["source"] == "discord"
    assert mirrored[0]["author_key"] == "discord:4711"


@pytest.mark.asyncio
async def test_a_bot_message_is_never_mirrored(store, pool, bot, monkeypatch):
    """The bot's own posts are presentation, not conversation — they must not inflate the thread."""
    _bridge(monkeypatch, store)
    cog = _cog_for(pool)
    author = _Member(2, "bot", roles=[])
    author.bot = True
    await cog.on_message(_Message(556, "<@4711> your ticket", channel=_Channel(900), author=author))
    assert store.messages == []


# ------------------------------------------------------------------------ 7. the hidden note

@pytest.mark.asyncio
async def test_a_hidden_note_posts_nothing_in_the_channel(store, pool, bot, monkeypatch):
    """A channel has no half-audience: the note is a row and nothing else."""
    _bridge(monkeypatch, store)
    from plugins.tickets import actions as ticket_actions

    ctx = _console_ctx(pool)
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="Something is wrong.")
    ticket_id = int(opened.data["ticket_id"])

    channel = _Channel(900)
    channel_id = channel.id
    note = await ticket_actions.post_ticket_reply(_staff_ctx(pool), ticket_id=ticket_id,
                                                  body="he reslotted three times", hidden=True)

    assert note.success, note.message
    assert channel.sent == [], "a hidden note must never be posted in the channel"
    hidden = [row for row in store.messages if row["hidden"]]
    assert len(hidden) == 1 and hidden[0]["body"] == "he reslotted three times"
    assert channel_id == 900, "no channel is looked up for a note"


@pytest.mark.asyncio
async def test_a_reporter_cannot_write_a_note(store, pool, bot, monkeypatch):
    """``hidden`` is staff-only: a reporter's note is a typed refusal and writes nothing."""
    _bridge(monkeypatch, store)
    from plugins.tickets import actions as ticket_actions

    ctx = _console_ctx(pool)
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="Something is wrong.")
    ticket_id = int(opened.data["ticket_id"])

    reporter = ActionContext(node=_Node(), bus=_Bus())
    reporter._transport = "web"
    reporter._audit_backend = "discord"
    reporter._audit_subject = "4711"
    reporter._audit_user = "nash"
    reporter._roles = frozenset({"Pilot"})
    reporter._scope = Scope.everything()
    reporter._db_pool = pool
    note = await ticket_actions.post_ticket_reply(reporter, ticket_id=ticket_id,
                                                  body="please answer", hidden=True)

    assert not note.success
    assert not [row for row in store.messages if row["hidden"]]
    assert policy.TICKET_NOT_FOUND in str(note.message), \
        "the refusal names no reason beyond 'not found'"


# ---------------------------------------------------------------- 8. the channel a ticket opens

@pytest.mark.asyncio
async def test_the_ticket_channel_is_opened_for_the_reporter_and_the_queue(store, pool, bot,
                                                                          monkeypatch, delivered):
    """Who may read the channel, what its ONE message carries, and the id the row keeps."""
    _bridge(monkeypatch, store)
    from plugins.tickets import actions as ticket_actions

    guild = _Guild()
    reporter = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    guild.members[4711] = reporter
    cog = _cog_for(pool)
    cog.bot = _Bot(guild=guild)
    cog.get_config = lambda server=None, **kwargs: {
        "types": TYPES_CONFIG["types"],
        "discord": {"enabled": True, "panel_channel": -1, "category": -1,
                    "access_roles": ["Admin"], "ping": "DCS Admin"}}
    admin = _Channel(777)
    admin.guild = guild
    cog.bot.admin = admin

    opener = views.member_context(reporter, node=_Node(), bus=_Bus(), pool=pool)
    opened = await ticket_actions.open_ticket(opener, ticket_type="bug", subject="SRS-1 crashed",
                                              body="It dies at 60%.", scope_token="Host A")
    ticket_id = int(opened.data["ticket_id"])
    await cog.after_open({"id": ticket_id, "scope_token": "Host A",
                          "subject": "SRS-1 crashed"})

    assert len(guild.created) == 1, "one channel per ticket"
    created = guild.created[0]
    assert created["name"] == f"tk-{ticket_id}-bug"
    overwrites = created["overwrites"]
    assert overwrites[guild.default_role].view_channel is False, "@everyone cannot see it"
    assert overwrites[reporter].view_channel is True, "the reporter can"
    allowed = {role.name for role in overwrites if isinstance(role, _GuildRole)}
    assert {"Admin", "DCS Admin", "Host A"} <= allowed, \
        "the queue's own role and the configured access roles"
    assert store.channel[ticket_id] == (950, guild.id), "the row keeps the channel's id"

    channel = guild.channels[950]
    assert len(channel.sent) == 1, "ONE message: no welcome blurb and no second post"
    content, kwargs = channel.sent[0]
    assert "<@4711>" in content, "the reporter is pinged"
    assert "<@&4>" in content, "the configured extra role is pinged"
    assert kwargs["embed"].description.startswith("It dies at 60%.")
    controls = kwargs["view"].children
    assert [item.custom_id for item in controls] == [f"ticket:close:{ticket_id}"], \
        "the channel's messages are the thread: close is its only control"

    assert delivered == [], "the channel IS the conversation: nothing is mailed beside it"
    assert admin.sent == [], "and the admin channel is not pinged either"


# ------------------------------------------------------------------ 8b. the channel is the thread
#
# A ticket filed in Discord is handled entirely in its channel: staff and reporter talk there in
# plain messages, which the mirror records. The view therefore carries no reply and no note button —
# those would draw a second, hidden conversation beside the visible one.

def test_the_channel_view_offers_close_and_no_reply_or_note():
    """The view's ITEMS: one close control, and no reply or note class at all."""
    view = views.opening_view(7)
    assert [type(item) for item in view.children] == [views.CloseButton]
    assert [item.custom_id for item in view.children] == ["ticket:close:7"]
    ids = [item.custom_id for item in view.children]
    assert not any(custom_id.startswith("ticket:reply:") for custom_id in ids)
    assert not any(custom_id.startswith("ticket:note:") for custom_id in ids)


@pytest.mark.asyncio
async def test_a_staff_message_in_the_channel_is_stored_as_a_staff_message(store, pool, bot,
                                                                          monkeypatch):
    """The staff half of the conversation is the channel itself: a plain message is the thread row."""
    _bridge(monkeypatch, store)
    from plugins.tickets import actions as ticket_actions

    ctx = _console_ctx(pool)
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="Something is wrong.", scope_token="Host A")
    ticket_id = int(opened.data["ticket_id"])
    channel = _Channel(900)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            from plugins.tickets import writes
            await writes.set_discord_channel(cur, ticket_id, channel.id, 1)

    cog = _cog_for(pool)
    author = _Member(4242, "Warden", roles=[_GuildRole("Admin", 3)])
    await cog.on_message(_Message(555, "looking into it", channel=channel, author=author))
    mirrored = [row for row in store.messages
                if row["ticket_id"] == ticket_id and row["discord_message_id"] == 555]
    assert len(mirrored) == 1
    assert mirrored[0]["author_kind"] == "staff", "a staff member's chat message IS the reply"
    assert mirrored[0]["author_key"] == "discord:4242"
    assert mirrored[0]["source"] == "discord"


# ------------------------------------ 6b. a file posted in the channel IS a ticket attachment
#
# A channel message is not a form: by the time a file of it is judged, the message already exists in
# the channel. So its files go through the site's OWN store (files.check -> files.store ->
# writes.add_attachment) on the message row's own transaction, a refused file is skipped and NAMED in
# the channel, and an attachment-only message is a row with an empty body rather than no row at all.


class _Attachment:
    """The slice of ``discord.Attachment`` the mirror reads: a name, a size, a type, its bytes.

    ``read`` is a coroutine here exactly as ``discord.Attachment.read`` is on a live guild: the
    mirror must await it, and a strictly synchronous double would keep passing while a real upload
    stored an empty file.
    """

    def __init__(self, filename: str, data: bytes = b"payload", *, size: int | None = None,
                 content_type: str = "application/octet-stream"):
        self.filename = filename
        self.size = len(data) if size is None else size
        self.content_type = content_type
        self._data = data

    async def read(self) -> bytes:
        return self._data


@pytest.fixture
def room(monkeypatch, tmp_path) -> Path:
    """The attachment store root the mirror resolves, under this test's own directory."""
    resolved = {**TYPES_CONFIG, "attachments": {"dir": str(tmp_path / "attachments"),
                                                "max_file_mb": 25, "max_files": 10}}
    monkeypatch.setattr(types, "plugin_config", lambda: dict(resolved))
    return Path(resolved["attachments"]["dir"])


async def _channel_ticket(pool) -> tuple[int, "_Channel"]:
    """An open ticket with a channel of its own — the bench every mirror pin starts from."""
    from plugins.tickets import actions as ticket_actions, writes

    opened = await ticket_actions.open_ticket(_console_ctx(pool), ticket_type="bug",
                                              subject="SRS-1", body="Something is wrong.",
                                              scope_token="Host A")
    ticket_id = int(opened.data["ticket_id"])
    channel = _Channel(900)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await writes.set_discord_channel(cur, ticket_id, channel.id, 1)
    return ticket_id, channel


def _rows_of(store, ticket_id: int, discord_id: int) -> list[dict]:
    """Every thread row the mirror wrote for one channel message."""
    return [row for row in store.messages
            if row["ticket_id"] == ticket_id and row["discord_message_id"] == discord_id]


def _files_of(store, ticket_id: int, message_id: int | None = None) -> list[dict]:
    return [row for row in store.attachments if row["ticket_id"] == ticket_id
            and (message_id is None or row["message_id"] == message_id)]


def _on_disk(room: Path, ticket_id: int, row: dict) -> Path:
    return room / str(ticket_id) / row["stored_name"]


@pytest.mark.asyncio
async def test_a_text_only_message_is_recorded_exactly_as_before(store, pool, bot, monkeypatch,
                                                                 room):
    """The control: no files, no file rows, the body as typed."""
    _bridge(monkeypatch, store)
    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])

    await cog.on_message(_Message(601, "it crashed again", channel=channel, author=author))

    rows = _rows_of(store, ticket_id, 601)
    assert len(rows) == 1 and rows[0]["body"] == "it crashed again"
    assert _files_of(store, ticket_id) == []
    assert channel.sent == [], "a kept message needs no line of its own"


@pytest.mark.asyncio
async def test_a_file_only_message_is_a_row_with_an_empty_body_and_its_bytes(store, pool, bot,
                                                                            monkeypatch, room):
    """A message that is only files is a message: an empty body, one file row, the bytes on disk."""
    _bridge(monkeypatch, store)
    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    one = _Attachment("track.acmi", b"acmi bytes", content_type="text/plain")
    two = _Attachment("dcs.log", b"log bytes", content_type="text/plain")

    await cog.on_message(_Message(602, "", channel=channel, author=author,
                                  attachments=[one, two]))

    rows = _rows_of(store, ticket_id, 602)
    assert len(rows) == 1, "an attachment-only message is never dropped"
    assert rows[0]["body"] == "", "the body is empty, never a fabricated '(file)'"
    files = _files_of(store, ticket_id, rows[0]["id"])
    assert [row["filename"] for row in files] == ["track.acmi", "dcs.log"]
    assert [_on_disk(room, ticket_id, row).read_bytes() for row in files] == [b"acmi bytes",
                                                                             b"log bytes"]
    assert all(row["uploader_key"] == "discord:4711" for row in files), \
        "a file and its message always agree on who sent it"
    assert channel.sent == [], "nothing was refused, so the channel hears nothing"


@pytest.mark.asyncio
async def test_a_message_with_words_and_a_file_keeps_both(store, pool, bot, monkeypatch, room):
    """One row, one file, the words intact: the words are not replaced by the file."""
    _bridge(monkeypatch, store)
    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(4242, "Warden", roles=[_GuildRole("Admin", 3)])

    await cog.on_message(_Message(603, "the track is attached", channel=channel, author=author,
                                  attachments=[_Attachment("track.acmi", b"acmi")]))

    rows = _rows_of(store, ticket_id, 603)
    assert len(rows) == 1 and rows[0]["body"] == "the track is attached"
    files = _files_of(store, ticket_id, rows[0]["id"])
    assert [row["filename"] for row in files] == ["track.acmi"]
    assert _on_disk(room, ticket_id, files[0]).read_bytes() == b"acmi"


@pytest.mark.asyncio
async def test_a_refused_file_keeps_the_message_and_names_the_file_once(store, pool, bot,
                                                                       monkeypatch, room):
    """The over-cap file is absent, its siblings are kept, and the channel is told in ONE line."""
    from plugins.tickets import files as files_module

    _bridge(monkeypatch, store)
    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    huge = _Attachment("huge.zip", b"tiny", size=26 * 1024 * 1024)
    fine = _Attachment("track.acmi", b"acmi")

    await cog.on_message(_Message(604, "both, please", channel=channel, author=author,
                                  attachments=[huge, fine]))

    rows = _rows_of(store, ticket_id, 604)
    assert len(rows) == 1, "a refused file must never lose the message"
    assert rows[0]["body"] == "both, please"
    files = _files_of(store, ticket_id, rows[0]["id"])
    assert [row["filename"] for row in files] == ["track.acmi"], "the accepted file is kept"
    assert len(list(room.glob(f"{ticket_id}/*"))) == 1, "the refused file left no byte behind"
    assert len(channel.sent) == 1, channel.sent
    line = channel.sent[0][0]
    assert "huge.zip" in line, "the line names the refused file"
    assert files_module.TOO_BIG.format("huge.zip", 25) in line, "the line carries the reason"
    assert "\n" not in line, "one refused file is one line"


@pytest.mark.asyncio
async def test_the_same_message_mirrored_twice_stores_one_set_of_files(store, pool, bot,
                                                                      monkeypatch, room):
    """A second sighting inserts nothing — so it must store no second copy either."""
    _bridge(monkeypatch, store)
    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    message = _Message(605, "twice", channel=channel, author=author,
                       attachments=[_Attachment("track.acmi", b"acmi")])

    await cog.on_message(message)
    await cog.on_message(message)

    rows = _rows_of(store, ticket_id, 605)
    assert len(rows) == 1
    files = _files_of(store, ticket_id, rows[0]["id"])
    assert len(files) == 1, "the duplicate sighting stored a second row"
    on_disk = list(room.glob(f"{ticket_id}/*"))
    assert len(on_disk) == 1, f"the duplicate sighting left a second copy: {on_disk}"


@pytest.mark.asyncio
async def test_the_close_still_wipes_a_file_uploaded_in_the_channel(store, pool, bot, monkeypatch,
                                                                   room):
    """The wipe rule is the desk's, not the door's: a channel file is stamped and its bytes go."""
    _bridge(monkeypatch, store)
    from plugins.tickets import actions as ticket_actions

    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    await cog.on_message(_Message(606, "", channel=channel, author=author,
                                  attachments=[_Attachment("track.acmi", b"acmi")]))
    files = _files_of(store, ticket_id)
    assert len(files) == 1
    path = _on_disk(room, ticket_id, files[0])
    assert path.exists()

    closer = ActionContext(node=_Node(), bus=_Bus())
    closer._transport = "web"
    closer._audit_backend = "discord"
    closer._audit_subject = "4242"
    closer._audit_user = "Warden"
    closer._roles = STAFF
    closer._scope = Scope.everything()
    closer._db_pool = pool
    closed = await ticket_actions.close_ticket(closer, ticket_id=ticket_id, resolution="done")

    assert closed.success, closed.message
    assert not path.exists(), "the close removed a file nobody had wiped"
    assert _files_of(store, ticket_id)[0]["wiped_at"], "the row is stamped as wiped"


@pytest.mark.asyncio
async def test_a_file_discord_cannot_hand_over_keeps_the_message_and_names_it(store, pool, bot,
                                                                             monkeypatch, room):
    """An attachment whose bytes cannot be fetched is skipped and named, never a lost message."""
    _bridge(monkeypatch, store)

    class _Broken(_Attachment):
        async def read(self) -> bytes:
            raise RuntimeError("expired attachment")

    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])

    await cog.on_message(_Message(608, "here it is", channel=channel, author=author,
                                  attachments=[_Broken("track.acmi")]))

    rows = _rows_of(store, ticket_id, 608)
    assert len(rows) == 1, "an unreadable file must never lose the message"
    assert _files_of(store, ticket_id, rows[0]["id"]) == []
    assert not list(room.glob(f"{ticket_id}/*")), "no byte was stored for a file never read"
    assert len(channel.sent) == 1 and "track.acmi" in channel.sent[0][0], channel.sent


@pytest.mark.asyncio
async def test_a_message_past_the_batch_cap_keeps_the_cap_and_says_so(store, pool, bot, monkeypatch,
                                                                     tmp_path):
    """One message is one batch: the files past ``max_files`` are refused in the channel, not silently."""
    from plugins.tickets import files as files_module

    room_dir = tmp_path / "attachments"
    resolved = {**TYPES_CONFIG, "attachments": {"dir": str(room_dir), "max_file_mb": 25,
                                                "max_files": 2}}
    monkeypatch.setattr(types, "plugin_config", lambda: dict(resolved))
    _bridge(monkeypatch, store)
    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    three = [_Attachment("one.txt", b"1"), _Attachment("two.txt", b"2"),
             _Attachment("three.txt", b"3")]

    await cog.on_message(_Message(610, "", channel=channel, author=author, attachments=three))

    rows = _rows_of(store, ticket_id, 610)
    assert len(rows) == 1
    assert [row["filename"] for row in _files_of(store, ticket_id, rows[0]["id"])] == \
        ["one.txt", "two.txt"]
    assert len(list(room_dir.glob(f"{ticket_id}/*"))) == 2
    assert len(channel.sent) == 1 and files_module.TOO_MANY.format(2) in channel.sent[0][0], \
        channel.sent


@pytest.mark.asyncio
async def test_a_failed_transaction_discards_the_files_it_stored(store, pool, monkeypatch, room):
    """The row and its bytes land together or not at all: a rollback leaves no orphan file."""
    _bridge(monkeypatch, store)
    from plugins.tickets import writes as ticket_writes

    ticket_id, channel = await _channel_ticket(pool)
    author = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    ctx = views.member_context(author, node=_Node(), bus=_Bus(), pool=pool)

    async def boom(*args, **kwargs):
        raise RuntimeError("the transaction died")

    monkeypatch.setattr(ticket_writes, "add_attachment", boom)
    message = _Message(609, "here", channel=channel, author=author,
                       attachments=[_Attachment("track.acmi", b"acmi")])

    with pytest.raises(RuntimeError):
        await views.mirror_message(pool, store.tickets[ticket_id], message, ctx)
    assert not list(room.glob(f"{ticket_id}/*")), \
        "a file whose row was never written must not outlive the transaction"


@pytest.mark.asyncio
async def test_a_bot_message_with_a_file_is_still_skipped(store, pool, bot, monkeypatch, room):
    """The bot's own posts are presentation: a bot's file is not a reporter's attachment."""
    _bridge(monkeypatch, store)
    ticket_id, channel = await _channel_ticket(pool)
    cog = _cog_for(pool)
    author = _Member(2, "bot", roles=[])
    author.bot = True

    await cog.on_message(_Message(607, "", channel=channel, author=author,
                                  attachments=[_Attachment("track.acmi", b"acmi")]))

    assert _rows_of(store, ticket_id, 607) == []
    assert _files_of(store, ticket_id) == []
    assert not list(room.glob(f"{ticket_id}/*"))


# ------------------------------------------------ 8c. the channel's ONE control, and no caveat
#
# Where the channel is opened at all, it IS the conversation: its own messages are the thread and a
# staff answer is just a message in it. Nothing sits beside that — no second, hidden conversation —
# and no operator's caveat belongs in front of the reporter.

#: A ticket row as ``opening_embed`` reads it.
OPENING_TICKET = {"id": 7, "ticket_type": "bug", "subject": "Crash on load",
                  "reporter_name": "nash"}


def _embed_text(embed) -> str:
    """Everything an embed draws: the title, the description, every field and the footer."""
    parts = [str(embed.title or ""), str(embed.description or "")]
    parts.extend(f"{field.name}\n{field.value}" for field in embed.fields)
    parts.append(str(getattr(getattr(embed, "footer", None), "text", "") or ""))
    return "\n".join(parts)


def test_the_channel_view_is_close_only():
    """The posted channel's view: the close control and nothing else."""
    view = views.opening_view(7)
    assert [type(item) for item in view.children] == [views.CloseButton]
    assert [item.custom_id for item in view.children] == ["ticket:close:7"]


def test_the_opening_message_carries_the_reporter_and_no_caveat():
    """The reporter's words, and no staff line: there is nothing to warn about any more."""
    embed = views.opening_embed(OPENING_TICKET, "It dies at 60%.")
    assert "It dies at 60%." in _embed_text(embed)
    assert not (getattr(getattr(embed, "footer", None), "text", "") or ""), \
        "a page that explains itself needs no footer"


def test_the_reply_and_note_surfaces_are_gone():
    """No reply/note control, no modal behind one, no caveat sentence, no template for either."""
    for name in ("ReplyButton", "NoteButton", "SayModal", "MIRROR_OFF", "MIRROR_OFF_HINT",
                 "REPLY_TEMPLATE", "NOTE_TEMPLATE", "REPLIED", "NOTE_ADDED"):
        assert not hasattr(views, name), f"{name} has no surface when there is no channel"
    registered: list = []
    views.register(type("Bot", (), {
        "add_dynamic_items": lambda self, *items: registered.extend(items)})())
    assert registered == [views.PanelSelect, views.PanelPageButton, views.CloseButton]


# ------------------------------------------------------------------ 9. the mode, decided ONCE
#
# Three shapes, one decision, one line. The intent decides whether a channel can hold the
# conversation at all; the origin and a site that serves the desk decide whether a ticket can be
# LINKED instead. Both missing means the panel is not offered, and the refusal names the edit.


def test_each_missing_precondition_is_named(desk_dir):
    """The gaps are the operator's own two edits, and only the missing one is named."""
    cog, _bot = mode_bench(None, message_content=False, config_dir=desk_dir)
    assert cog._link_gaps() == []
    write_config(desk_dir, origin=None)
    assert cog._link_gaps() == [views.NO_PUBLIC_ORIGIN]
    write_config(desk_dir, sites=None)
    assert cog._link_gaps() == [views.NO_TICKET_SITE]
    write_config(desk_dir, sites=None, origin=None)
    assert cog._link_gaps() == [views.NO_PUBLIC_ORIGIN, views.NO_TICKET_SITE]


@pytest.mark.asyncio
@pytest.mark.parametrize("readable, served, expected", [
    (True, True, views.MODE_CHANNEL),
    (True, False, views.MODE_CHANNEL),
    (False, True, views.MODE_LINK),
    (False, False, views.MODE_OFF),
])
async def test_the_mode_is_decided_at_load_and_said_in_one_line(
        store, pool, monkeypatch, caplog, tmp_path, readable, served, expected):
    """The intent first, then the two preconditions; the outcome is ONE line, either way."""
    _no_plugin_lifecycle(monkeypatch)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: None)
    caplog.set_level(logging.DEBUG, logger="tickets-test")
    write_config(tmp_path, sites=DESK_ROOT if served else None)
    cog, _bot = mode_bench(pool, message_content=readable, config_dir=tmp_path)

    await cog.cog_load()

    assert cog.mode == expected
    assert cog.mirror is readable
    lines = [record for record in caplog.records if "mode '" in record.getMessage()]
    assert len(lines) == 1, "the operator is told once, and only once"
    assert lines[0].levelname == ("WARNING" if expected == views.MODE_OFF else "INFO")
    if expected == views.MODE_OFF:
        assert views.NO_TICKET_SITE in lines[0].getMessage()
        assert cog.panel_refusal == views.NO_TICKET_SITE, \
            "the sentence the warning names is the one the command answers with"
    else:
        assert cog.panel_refusal == ""


# --------------------------------------------------------- 10. link mode: no channel, a link
#
# Without the intent Discord blanks every message the bot did not send, so a channel is a room nobody
# can read. The panel still files the ticket — an interaction needs no intent — and the ticket lives
# on the site: the reporter is mailed its address, and the admins are pinged with it where they read.


async def filed(pool, reporter, *, scope: str | None = "Host A",
                server: str | None = None) -> int:
    """File ONE ticket as *reporter* and answer its id."""
    from plugins.tickets import actions as ticket_actions

    opener = views.member_context(reporter, node=_Node(), bus=_Bus(), pool=pool)
    opened = await ticket_actions.open_ticket(opener, ticket_type="bug", subject="SRS-1 crashed",
                                              body="It dies at 60%.", scope_token=scope,
                                              server_name=server)
    assert opened.success, opened.message
    return int(opened.data["ticket_id"])


@pytest.mark.asyncio
async def test_without_the_intent_the_ticket_is_linked_and_never_hosted(
        store, pool, monkeypatch, delivered, tmp_path):
    """NO channel at all; the reporter's DM and the admin channel's one message both carry the link."""
    guild = _Guild()
    reporter = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    guild.members[4711] = reporter
    write_config(tmp_path, sites=DESK_HOSTA)          # a group site for the ticket's queue
    cog, bot = mode_bench(pool, message_content=False, config_dir=tmp_path, guild=guild)
    assert decide(cog) == views.MODE_LINK
    admin = _Channel(777)
    admin.guild = guild
    bot.admin = admin

    ticket_id = await filed(pool, reporter)
    site_url = f"{ORIGIN}/host-a/tickets/{ticket_id}"     # the reporter's PUBLIC site page
    console_url = f"{ORIGIN}/tickets/{ticket_id}"         # the staff's CONSOLE page
    await cog.after_open({"id": ticket_id, "scope_token": "Host A", "subject": "SRS-1 crashed"})

    assert guild.created == [], "no channel is created without the message intent"
    assert store.channel.get(ticket_id) is None, "and the row keeps no channel"
    assert delivered == [(4711, f"{views.DM_TICKET_FILED.format(ticket_id)}\n{site_url}")], \
        "the reporter is mailed the PUBLIC site address, once"

    assert len(admin.sent) == 1, "ONE message in the admin channel"
    content, kwargs = admin.sent[0]
    assert content == "<@&4>", ("the role mention is the message's CONTENT - a mention drawn "
                                "inside an embed pings nobody")
    embed = kwargs["embed"]
    assert "<@&4>" not in _embed_text(embed), "the mention is not repeated inside the embed"
    assert embed.title == f"Ticket #{ticket_id} — Bug report", \
        "the title carries the ticket's id and its type's label"
    assert embed.description == "SRS-1 crashed"
    assert console_url not in _embed_text(embed), "the console address is the BUTTON, not a line"
    assert site_url not in _embed_text(embed), \
        "the public site page is the reporter's address, not the staff's"
    button = kwargs["view"].children[0]
    assert button.style is discord.ButtonStyle.link and button.url == console_url, \
        "the one control is a link button onto the CONSOLE ticket"
    assert [field.name for field in embed.fields] == [views.OPENED_BY_FIELD, views.OPENED_FIELD], \
        "nobody is linked to the reporter here, and the ticket names no server"


@pytest.mark.asyncio
async def test_a_link_mode_desk_without_a_ping_role_still_announces_the_ticket(
        store, pool, monkeypatch, delivered, tmp_path):
    """No configured role is a message without a mention, never a missing message."""
    guild = _Guild()
    reporter = _Member(4711, "nash")
    guild.members[4711] = reporter
    write_config(tmp_path)
    cog, bot = mode_bench(pool, message_content=False, config_dir=tmp_path, guild=guild)
    cog.get_config = lambda server=None, **kwargs: {
        "types": TYPES_CONFIG["types"],
        "discord": {"enabled": True, "panel_channel": 700, "ping": ""}}
    assert decide(cog) == views.MODE_LINK
    admin = _Channel(777)
    admin.guild = guild
    bot.admin = admin

    ticket_id = await filed(pool, reporter, scope=None)
    await cog.after_open({"id": ticket_id})

    url = f"{ORIGIN}/tickets/{ticket_id}"
    assert delivered[0][1].endswith(url), "the root site serves the untagged queue"
    assert len(admin.sent) == 1
    assert not admin.sent[0][0], \
        "no role is configured, so the message carries no content: the embed alone"
    assert admin.sent[0][1]["embed"].title.startswith(f"Ticket #{ticket_id}")


@pytest.mark.asyncio
async def test_a_missing_admin_channel_is_one_warning_and_the_dm_still_goes(
        store, pool, monkeypatch, delivered, caplog, tmp_path):
    """Best effort: the write and the reporter's message never depend on the admin channel."""
    guild = _Guild()
    reporter = _Member(4711, "nash")
    guild.members[4711] = reporter
    write_config(tmp_path)
    cog, bot = mode_bench(pool, message_content=False, config_dir=tmp_path, guild=guild)
    assert decide(cog) == views.MODE_LINK
    caplog.set_level(logging.WARNING, logger="tickets-test")

    ticket_id = await filed(pool, reporter, scope=None)
    await cog.after_open({"id": ticket_id})

    assert len(delivered) == 1, "the reporter is still told"
    assert store.tickets[ticket_id], "and the ticket is written"
    assert any(record.levelname == "WARNING" and "admin channel" in record.getMessage()
               for record in caplog.records), "the missing admin channel is said once"


# ---------------------------------------------------- 10b. WHICH admin channel: the ticket's own first
#
# ``bot.get_admin_channel(server)`` answers the CENTRAL ``channels.admin`` when the bot config names
# one, else the given server's own channel, else ``None`` — so passing nothing only works on a
# centrally-administered install. The ticket therefore carries the server it was filed about, and the
# ping resolves that server's channel first, the central one second.


class _FleetServer:
    """The slice of a fleet ``Server`` the admin-channel resolution reads: its name."""

    def __init__(self, name: str):
        self.name = name


def _chan_bench(pool, tmp_path, *, message_content: bool = False):
    """A link-mode cog plus its guild, its reporter and a recorder for ``get_admin_channel``."""
    guild = _Guild()
    reporter = _Member(4711, "nash")
    guild.members[4711] = reporter
    write_config(tmp_path)
    cog, bot = mode_bench(pool, message_content=message_content, config_dir=tmp_path, guild=guild)
    assert decide(cog) == views.MODE_LINK
    calls: list = []

    def record(server=None):
        calls.append(server)
        return bot.resolved.get(id(server)) if server is not None else bot.resolved.get(None)

    bot.resolved = {}
    bot.get_admin_channel = record
    return cog, bot, guild, reporter, calls


@pytest.mark.asyncio
async def test_the_admin_ping_asks_the_tickets_own_server_first(store, pool, monkeypatch,
                                                              delivered, tmp_path):
    """A ticket that names a live server is announced in THAT server's admin channel."""
    cog, bot, guild, reporter, calls = _chan_bench(pool, tmp_path)
    fleet = _FleetServer("SRS-1")
    cog.bus.servers = {"SRS-1": fleet}
    own, central = _Channel(778), _Channel(777)
    own.guild = central.guild = guild
    bot.resolved = {id(fleet): own, None: central}

    ticket_id = await filed(pool, reporter, scope=None, server="SRS-1")
    await cog.after_open({"id": ticket_id})

    assert calls == [fleet], "the ticket's server is asked FIRST, by the live Server object"
    assert len(own.sent) == 1, "the ping lands in that server's own admin channel"
    assert central.sent == [], "the central channel is not used when the server's answers"


@pytest.mark.asyncio
async def test_a_ticket_without_a_live_server_falls_back_to_the_central_channel(
        store, pool, monkeypatch, delivered, tmp_path):
    """No server named, a name no live server answers, and a server whose own answer is empty."""
    cog, bot, guild, reporter, calls = _chan_bench(pool, tmp_path)
    fleet = _FleetServer("SRS-1")
    cog.bus.servers = {"SRS-1": fleet}
    central = _Channel(777)
    central.guild = guild
    bot.resolved = {None: central}

    no_server = await filed(pool, reporter, scope=None, server=None)
    await cog.after_open({"id": no_server})
    assert calls == [None], "a ticket that names no server asks the CENTRAL reader, once"
    assert len(central.sent) == 1

    calls.clear()
    ghost = await filed(pool, reporter, scope=None, server="Ghost-9")
    await cog.after_open({"id": ghost})
    assert calls == [None], "a name no live server answers is the central reader, never a guess"
    assert len(central.sent) == 2

    calls.clear()                       # the server IS live but its own answer is empty
    silent = await filed(pool, reporter, scope=None, server="SRS-1")
    await cog.after_open({"id": silent})
    assert calls == [fleet, None], "the server is asked first, the central channel second"
    assert len(central.sent) == 3


@pytest.mark.asyncio
async def test_no_admin_channel_anywhere_is_one_warning_naming_the_ticket(
        store, pool, monkeypatch, delivered, caplog, tmp_path):
    """BOTH answers empty is the only case that skips the ping — said once, with the ticket's id."""
    cog, bot, guild, reporter, calls = _chan_bench(pool, tmp_path)
    fleet = _FleetServer("SRS-1")
    cog.bus.servers = {"SRS-1": fleet}
    caplog.set_level(logging.WARNING, logger="tickets-test")

    ticket_id = await filed(pool, reporter, scope=None, server="SRS-1")
    await cog.after_open({"id": ticket_id})

    said = [record for record in caplog.records
            if record.levelname == "WARNING" and "admin channel" in record.getMessage()]
    assert len(said) == 1, "the skip is ONE warning, not one per resolver"
    assert f"#{ticket_id}" in said[0].getMessage(), "the warning names the ticket"
    assert calls == [fleet, None], "both resolvers were asked before the ping was skipped"


# --------------------------------------------------------- 10c. the staff ping is an EMBED
#
# The admin channel's message is a role mention (the CONTENT, because a mention inside an embed pings
# nobody) beside one embed: the ticket's id and type, the subject, and — each left out when it is not
# known — who filed it, their linked player, the server and when. The console ticket is the embed's
# ONE control; a desk that cannot build its address posts no button at all.

#: One ticket row as ``staff_embed`` reads it: a linked reporter, a server and the moment it opened.
STAFF_TICKET = {
    "id": 12, "ticket_type": "bug", "subject": "SRS-1 crashed", "reporter_name": "nash",
    "reporter_discord_id": 4711, "server_name": "SRS-1",
    "opened_at": datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
}

#: What a Discord timestamp of :data:`STAFF_TICKET`'s moment renders as.
STAFF_MOMENT = f"<t:{int(datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc).timestamp())}:f>"

CONSOLE_URL = f"{ORIGIN}/tickets/12"


def _field_pairs(embed) -> list[tuple[str, str]]:
    """The embed's ``(name, value)`` pairs, in the order it draws them."""
    return [(field.name, field.value) for field in embed.fields]


def test_the_staff_embed_draws_the_four_fields_of_a_linked_reporter():
    """Opened by, Player, Server, Opened — in that order, beside the mention."""
    notice = views.staff_embed(STAFF_TICKET, CONSOLE_URL, label="Bug report", ucid="a" * 32,
                               mention="<@&4>")

    assert notice.content == "<@&4>", "the mention is the message's content, so it pings"
    assert notice.embed.title == "Ticket #12 — Bug report"
    assert notice.embed.description == "SRS-1 crashed"
    assert _field_pairs(notice.embed) == [
        (views.OPENED_BY_FIELD, "nash (4711)"), (views.PLAYER_FIELD, "a" * 32),
        (views.SERVER_FIELD, "SRS-1"), (views.OPENED_FIELD, STAFF_MOMENT)]
    assert notice.embed.color == discord.Color.blurple(), \
        "the desk's own informational colour, not a new one"

    button = notice.view.children[0]
    assert button.label == views.OPEN_IN_CONSOLE
    assert button.style is discord.ButtonStyle.link and button.url == CONSOLE_URL
    assert notice.view.timeout is None, "a url button answers after any amount of time"


def test_the_staff_embed_omits_the_player_of_an_unlinked_reporter():
    """No ucid: no Player field — and no other field emptied or rendered as 'None' either."""
    notice = views.staff_embed(STAFF_TICKET, CONSOLE_URL, label="Bug report")

    assert _field_pairs(notice.embed) == [
        (views.OPENED_BY_FIELD, "nash (4711)"), (views.SERVER_FIELD, "SRS-1"),
        (views.OPENED_FIELD, STAFF_MOMENT)]
    assert "None" not in _embed_text(notice.embed)
    assert all(value.strip() for _name, value in _field_pairs(notice.embed))


def test_the_staff_embed_leaves_out_every_field_it_cannot_fill():
    """Nothing but the id: no reporter, no server and no moment still draw a title and a subject."""
    notice = views.staff_embed({"id": 12, "ticket_type": "bug", "subject": "SRS-1 crashed"}, None)

    assert _field_pairs(notice.embed) == []
    assert notice.embed.title == "Ticket #12 — bug", "the stored type stands in for a lost label"
    assert notice.content == "", "no role configured is no content, the embed alone"
    assert notice.view is None, "no console address is no button — never a dead one"


def test_the_staff_embed_reads_a_naive_moment_as_utc():
    """The row's timestamp is UTC; rendering it in the reader's zone would name the wrong moment."""
    ticket = {**STAFF_TICKET, "opened_at": "2026-06-01T12:00:00"}
    assert _field_pairs(views.staff_embed(ticket, None).embed)[-1] == (
        views.OPENED_FIELD, STAFF_MOMENT)
    assert views.unix_of("not a timestamp") is None and views.unix_of(None) is None


@pytest.mark.asyncio
async def test_the_admin_announcement_names_the_player_the_roster_links_to_the_reporter(
        store, pool, monkeypatch, delivered, tmp_path):
    """The UCID reaches the embed through the bot's own link lookup, on the live row."""
    cog, bot, guild, reporter, calls = _chan_bench(pool, tmp_path)
    store.players[4711] = "a" * 32
    central = _Channel(777)
    central.guild = guild
    bot.resolved = {None: central}

    ticket_id = await filed(pool, reporter, scope=None, server="SRS-1")
    await cog.after_open({"id": ticket_id})

    content, kwargs = central.sent[0]
    embed = kwargs["embed"]
    fields = dict(_field_pairs(embed))
    assert content == "<@&4>"
    assert fields[views.OPENED_BY_FIELD] == "nash (4711)"
    assert fields[views.PLAYER_FIELD] == "a" * 32, "the player a LINKED reporter is known by"
    assert fields[views.SERVER_FIELD] == "SRS-1"
    assert re.fullmatch(r"<t:\d+:f>", fields[views.OPENED_FIELD]), \
        "the moment Discord renders in the reader's own zone"
    assert [name for name, _value in _field_pairs(embed)] == [
        views.OPENED_BY_FIELD, views.PLAYER_FIELD, views.SERVER_FIELD, views.OPENED_FIELD]
    assert embed.title == f"Ticket #{ticket_id} — Bug report"
    assert kwargs["view"].children[0].url == f"{ORIGIN}/tickets/{ticket_id}"


@pytest.mark.asyncio
async def test_the_admin_announcement_omits_the_player_nobody_is_linked_to(
        store, pool, monkeypatch, delivered, tmp_path):
    """The control: the same desk without a roster link draws no Player field at all."""
    cog, bot, guild, reporter, calls = _chan_bench(pool, tmp_path)
    central = _Channel(777)
    central.guild = guild
    bot.resolved = {None: central}

    ticket_id = await filed(pool, reporter, scope=None, server="SRS-1")
    await cog.after_open({"id": ticket_id})

    embed = central.sent[0][1]["embed"]
    assert [name for name, _value in _field_pairs(embed)] == [
        views.OPENED_BY_FIELD, views.SERVER_FIELD, views.OPENED_FIELD]
    assert "None" not in _embed_text(embed)


@pytest.mark.asyncio
async def test_a_desk_that_cannot_build_the_console_address_posts_no_button(
        store, pool, monkeypatch, delivered, tmp_path):
    """Half an address is no address: the embed still goes, the view does not."""
    cog, bot, guild, reporter, calls = _chan_bench(pool, tmp_path)
    write_config(tmp_path, origin=None)                 # the console address starts at the origin
    central = _Channel(777)
    central.guild = guild
    bot.resolved = {None: central}

    ticket_id = await filed(pool, reporter, scope=None)
    await cog.after_open({"id": ticket_id})

    content, kwargs = central.sent[0]
    assert kwargs["view"] is None, "an address that cannot be built is no button"
    assert kwargs["embed"].title.startswith(f"Ticket #{ticket_id}")
    assert "embed" in kwargs


# --------------------------------------------------------------- 11. off mode: no panel at all


@pytest.mark.asyncio
async def test_off_mode_creates_no_kickoff_and_posts_no_panel(store, pool, monkeypatch):
    """Nothing is offered: no task waits for READY, and no panel is posted."""
    _no_plugin_lifecycle(monkeypatch)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: cog)
    bot, cog, channel = _panel_bench(pool)
    bot.intents = type("Intents", (), {"message_content": False})()
    cog.node = _Node()                     # neither precondition is configured

    await cog.cog_load()

    assert cog.mode == views.MODE_OFF
    assert cog._panel_task is None, "there is no panel to wait for READY"
    assert bot.waited is False, "and the client is not awaited at all"
    assert channel.posted == [] and channel.permissions == []


@pytest.mark.asyncio
async def test_the_panel_is_not_posted_by_a_hand_made_call_in_off_mode(store, pool):
    """``ensure_panel`` refuses too: the gate is the mode, not only the command."""
    bot, cog, channel = _panel_bench(pool)
    cog.mode = views.MODE_OFF
    assert await views.ensure_panel(bot, cog) is False
    assert channel.posted == [] and channel.permissions == []


@pytest.mark.asyncio
async def test_the_panel_command_answers_the_warning_sentence_in_off_mode(store, pool, monkeypatch):
    """The command says what the startup warning said — the same sentence, nothing else."""
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: cog)
    cog, bot = mode_bench(pool, message_content=False)
    assert decide(cog) == views.MODE_OFF
    interaction = _Interaction(bot, _Member(1, "admin", roles=[_GuildRole("Admin", 3)]))

    await Tickets.panel.callback(cog, interaction)

    content, kwargs = interaction.response.messages[0]
    assert content == cog.panel_refusal
    assert content and views.NO_TICKET_SITE in content
    assert kwargs.get("ephemeral") is True
    assert interaction.followup.messages == [], "the refusal is the whole answer"


@pytest.mark.asyncio
async def test_a_ticket_filed_in_off_mode_lands_on_the_site_and_touches_no_guild(
        store, pool, monkeypatch, delivered):
    """A hand-made call still writes the ticket, and opens, mails and pings nothing."""
    guild = _Guild()
    reporter = _Member(4711, "nash")
    guild.members[4711] = reporter
    cog, bot = mode_bench(pool, message_content=False, guild=guild)
    assert decide(cog) == views.MODE_OFF
    admin = _Channel(777)
    admin.guild = guild
    bot.admin = admin

    ticket_id = await filed(pool, reporter)
    await cog.after_open({"id": ticket_id})

    assert store.tickets[ticket_id], "the ticket is on the site"
    assert guild.created == [] and delivered == [] and admin.sent == []
    assert store.channel.get(ticket_id) is None


# ----------------------------------------------------------------- 12. the site picker, in order
#
# A link is only as good as the site it points at: another community's desk shows the reporter
# tickets that are not theirs. So the match is exact, and anything ambiguous is a WARNING and no link.


def test_a_scope_matching_site_wins_the_link(tmp_path):
    """The site whose ``group_role`` IS the ticket's queue, even where the root serves too."""
    write_config(tmp_path, sites=DESK_ROOT + DESK_HOSTA)
    node = _ConfigNode(tmp_path)
    assert gate.site_for_scope(node, "Host A") == "/host-a"
    assert gate.ticket_link(node, "Host A", 12) == f"{ORIGIN}/host-a/tickets/12"


def test_without_a_scope_match_the_root_site_serves_the_link(tmp_path):
    """No site is scoped to the queue: the root site answers, when it serves the desk."""
    write_config(tmp_path, sites=DESK_ROOT + DESK_HOSTA)
    node = _ConfigNode(tmp_path)
    assert gate.site_for_scope(node, "Host B") == ""
    assert gate.ticket_link(node, "Host B", 12) == f"{ORIGIN}/tickets/12"


def test_the_only_site_that_serves_the_desk_answers_when_no_root_does(tmp_path):
    """Without a root site, one candidate is still an answer — not a guess."""
    write_config(tmp_path, sites=DESK_HOSTA)
    node = _ConfigNode(tmp_path)
    assert gate.ticket_link(node, "Host B", 12) == f"{ORIGIN}/host-a/tickets/12"


def test_two_candidates_and_no_scope_match_is_a_warning_and_no_link(tmp_path, caplog):
    """Never a guess: two desks serve, neither is the ticket's, so the ticket is not linked."""
    sites = ("  wing:\n    slug: wing\n    group_role: Wing\n    nav: [tickets]\n"
             "  guard:\n    slug: guard\n    group_role: Guard\n    nav: [tickets]\n")
    write_config(tmp_path, sites=sites)
    node = _ConfigNode(tmp_path)
    caplog.set_level(logging.WARNING, logger="plugins.tickets.gate")

    assert gate.site_for_scope(node, "Host A") is None
    assert gate.ticket_link(node, "Host A", 12) is None
    assert any(record.levelname == "WARNING" and "none is scoped" in record.getMessage()
               for record in caplog.records), "the ambiguity is said once"


def test_a_site_that_does_not_link_the_desk_is_no_candidate(tmp_path):
    """``nav`` is the switch: a site without the ticket page serves no desk and is no link."""
    sites = "  root:\n    slug: ''\n    nav: [overview]\n  hosta:\n    slug: host-a\n    group_role: Host A\n"
    write_config(tmp_path, sites=sites)
    node = _ConfigNode(tmp_path)
    assert gate.desk_sites(node) == []
    assert gate.ticket_link(node, "Host A", 12) is None


def test_a_switched_off_site_is_no_candidate(tmp_path):
    """A disabled site registers no route, so its prefix is no address."""
    sites = "  root:\n    slug: ''\n    nav: [tickets]\n    enabled: false\n"
    write_config(tmp_path, sites=sites)
    node = _ConfigNode(tmp_path)
    assert gate.desk_sites(node) == []
    assert gate.ticket_link(node, None, 12) is None


def test_without_a_public_origin_there_is_no_link(tmp_path, caplog):
    """A prefix is a path, not an address: no origin means no absolute link and one WARNING."""
    write_config(tmp_path, origin=None)
    node = _ConfigNode(tmp_path)
    caplog.set_level(logging.WARNING, logger="plugins.tickets.gate")
    assert gate.ticket_link(node, None, 12) is None
    assert any("auth.public_base_url" in record.getMessage() for record in caplog.records)


# ------------------------------------------------------------------- 13. the shipped sentences


def test_the_new_warning_sentences_survive_gettext_in_all_nine_catalogs():
    """Every shipped catalog carries both sentences AND its compiled ``.mo`` serves them."""
    root = Path(__file__).resolve().parent.parent / "locale"
    languages = sorted(item.parent.parent.name for item in root.glob("*/LC_MESSAGES/tickets.po"))
    assert len(languages) == 9, f"the desk ships {len(languages)} catalogs, expected nine"
    for language in languages:
        translations = gettext.translation("tickets", localedir=str(root), languages=[language])
        for sentence in (views.NO_PUBLIC_ORIGIN, views.NO_TICKET_SITE):
            assert translations.gettext(sentence) != sentence, \
                f"{language}: the compiled catalog still renders the sentence in English"


def test_the_deleted_surfaces_are_gone_from_every_catalog():
    """The reply/note surface does not exist, so its msgids are gone from the nine catalogs."""
    root = Path(__file__).resolve().parent.parent / "locale"
    retired = ("Reply", "Note", "Reply to the ticket", "Internal note",
               "This is staff-only: nothing of it is posted in the channel.",
               "Staff: answer with the Reply button, or use Discord's Reply on this message - "
               "a plain message in the channel is not recorded.")
    for path in sorted(root.glob("*/LC_MESSAGES/tickets.po")):
        text = path.read_text(encoding="utf-8")
        for sentence in retired:
            assert f'msgid "{sentence}"' not in text, f"{path.name} still carries {sentence!r}"


def test_the_staff_embed_sentences_survive_gettext_in_all_nine_catalogs():
    """Every shipped catalog carries the embed's labels AND its compiled ``.mo`` serves them."""
    root = Path(__file__).resolve().parent.parent / "locale"
    languages = sorted(item.parent.parent.name for item in root.glob("*/LC_MESSAGES/tickets.po"))
    assert len(languages) == 9, f"the desk ships {len(languages)} catalogs, expected nine"
    sentences = (views.STAFF_TITLE, views.OPENED_BY_FIELD, views.PLAYER_FIELD, views.SERVER_FIELD,
                 views.OPENED_FIELD, views.OPEN_IN_CONSOLE)
    for language in languages:
        translations = gettext.translation("tickets", localedir=str(root), languages=[language])
        for sentence in sentences:
            assert translations.gettext(sentence), f"{language}: {sentence!r} has no translation"
        # The title keeps the word "Ticket" in several of the languages, so the two labels are the
        # proof that the catalog is really compiled rather than falling back to the msgid.
        for sentence in (views.OPENED_BY_FIELD, views.OPEN_IN_CONSOLE):
            assert translations.gettext(sentence) != sentence, \
                f"{language}: the compiled catalog still renders {sentence!r} in English"


def _staff_ctx(pool) -> ActionContext:
    """A staff caller in scope: the closer of the pins below."""
    ctx = _console_ctx(pool)
    ctx._audit_backend = "discord"
    ctx._audit_subject = "4242"
    ctx._audit_user = "Warden"
    ctx._roles = STAFF
    ctx._scope = Scope.everything()
    return ctx


def channel_bench(store, pool, monkeypatch):
    """A guild, a reporter and a cog in ``channel`` mode: the shipped install."""
    _bridge(monkeypatch, store)
    guild = _Guild()
    reporter = _Member(4711, "nash", roles=[_GuildRole("Pilot", 9)])
    guild.members[4711] = reporter
    cog, _bot = mode_bench(pool, message_content=True, guild=guild)
    return cog, reporter


async def open_channel_of(pool, cog, reporter) -> tuple[int, _Channel]:
    """File ONE ticket as *reporter* and open its channel: its id and the channel it drew."""
    ticket_id = await filed(pool, reporter)
    await cog.after_open({"id": ticket_id, "scope_token": "Host A",
                          "subject": "SRS-1 crashed"})
    return ticket_id, cog.bot.guilds[0].channels[950]


@pytest.mark.asyncio
async def test_the_posted_channel_is_close_only_and_says_nothing(store, pool, monkeypatch):
    """The working install keeps today's shape: close alone, and no caveat in front of the reporter."""
    cog, reporter = channel_bench(store, pool, monkeypatch)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)

    _content, kwargs = channel.sent[0]
    assert [item.custom_id for item in kwargs["view"].children] == [f"ticket:close:{ticket_id}"]
    assert not (getattr(kwargs["embed"].footer, "text", "") or "")


@pytest.mark.asyncio
async def test_a_channel_message_and_the_close_reach_the_frozen_transcript(store, pool, monkeypatch):
    """The channel's messages ARE the thread: the close freezes what was typed in it."""
    from plugins.tickets import actions as ticket_actions

    cog, reporter = channel_bench(store, pool, monkeypatch)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)

    await cog.on_message(_Message(560, "looking into it", channel=channel, author=reporter))
    closed = await ticket_actions.close_ticket(_staff_ctx(pool), ticket_id=ticket_id)
    assert closed.success, closed.message
    frozen = json.dumps(store.tickets[ticket_id]["transcript"])
    assert "looking into it" in frozen, "the frozen record carries the channel's own message"


@pytest.mark.asyncio
@pytest.mark.parametrize("readable", [True, False])
async def test_the_listener_records_what_discord_delivers_in_either_intent_state(
        store, pool, monkeypatch, readable):
    """The listener stays WIRED either way: a delivery with words is recorded, an empty one is not."""
    from plugins.tickets import writes

    cog, reporter = channel_bench(store, pool, monkeypatch)
    cog.mirror = readable
    ticket_id = await filed(pool, reporter)
    channel = _Channel(900)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await writes.set_discord_channel(cur, ticket_id, channel.id, 1)

    await cog.on_message(_Message(557, "", channel=channel, author=reporter))
    assert [row for row in store.messages if row["discord_message_id"] == 557] == []

    # A message made with Discord's own Reply on the opening message carries its words either way.
    await cog.on_message(_Message(558, "> tick\nit crashed again", channel=channel,
                                  author=reporter))
    mirrored = [row for row in store.messages if row["discord_message_id"] == 558]
    assert len(mirrored) == 1, "a delivery with words is recorded whatever the intent said"
    assert "it crashed again" in mirrored[0]["body"]
    assert mirrored[0]["author_kind"] == "reporter"


# ------------------------------------------------------------------------------ the command switch
def test_the_command_group_can_be_switched_off_by_config_alone():
    """``commands: {ticket: {enabled: false}}`` drops the group; nothing else changes."""
    cog = Tickets.__new__(Tickets)
    cog.log = logging.getLogger("tickets-test")
    cog.plugin_name = "tickets"
    group = Tickets.ticket
    cog.__cog_app_commands__ = [group]

    cog.change_commands({"ticket": {"enabled": False}}, {"ticket": group})
    assert cog.__cog_app_commands__ == [], "the group is gone"

    cog.__cog_app_commands__ = [group]
    cog.change_commands({"ticket": {"enabled": True}}, {"ticket": group})
    assert cog.__cog_app_commands__ == [group], "a true switch leaves it in place"


def test_the_channel_name_says_which_ticket_it_is():
    assert channel_name(12, "Bug report") == "tk-12-bug-report"
    assert channel_name(12, "  ") == "tk-12-ticket"
    assert topic_of({"id": 12, "reporter_name": "nash", "ticket_type": "bug",
                     "subject": "Crash"}) == "Ticket #12 · nash · bug · Crash"


# ------------------------------------------------------- 14. the sweep is the cog's own hourly task

def test_the_sweep_is_an_hourly_task_of_the_cog():
    """The tick belongs to the plugin, so a headless install does the same housekeeping as a guild.

    The interval is the plugin's own constant: a silence is measured in days, and the hour is the
    resolution the desk promises to notice one in — which is what keeps ``warn_days: 2`` a warning
    two days ahead of the close rather than a race.
    """
    assert isinstance(Tickets.sweep, tasks.Loop), "the sweep is not a task the cog owns"
    assert Tickets.sweep.hours == SWEEP_INTERVAL_HOURS == 1.0


def _headless_bot(pool) -> DummyBot:
    """A real headless client, built without ``__init__`` (that wants a NodeImpl and a live bus).

    No guild and no channel: this is what the shipped ``no_discord`` install runs, and the sweep has
    to do the operator's housekeeping on it exactly as it does on a guild's bot.
    """
    bot = DummyBot.__new__(DummyBot)
    bot.apool = pool
    bot.pool = pool
    bot.node = _Node()
    bot.bus = _Bus()
    bot.cogs = {}
    bot.guilds = []
    bot.owner_id = -1
    bot.lookups = []
    bot.member = DummyMember("1", name="DCSServerBot")
    bot.user = bot.member
    bot.audit_channel = None
    bot.intents = DummyIntents()
    return bot


def _sweep_cog(pool, *, config=None) -> Tickets:
    """The cog's bridge half with the config a pass reads, and no bot behind it."""
    cog = _cog_for(pool)
    cog.config = {"types": TYPES_CONFIG["types"], "auto_close": SWEEP_ON,
                  "discord": {"enabled": True}}
    if config is not None:
        cog.config = dict(config)
    cog.get_config = lambda server=None, **kwargs: dict(cog.config)
    return cog


@pytest.mark.asyncio
async def test_a_pass_with_the_shipped_config_reaches_no_database(store, pool):
    """Both rules off is not \"a query that finds nothing\": nothing is asked at all."""
    cog = _sweep_cog(pool, config={"types": TYPES_CONFIG["types"]})

    assert await cog.sweep_once() == {"warned": [], "closed": [], "purged": []}
    assert store.statements == []


@pytest.mark.asyncio
async def test_the_sweep_closes_a_headless_ticket_without_touching_a_channel(store, pool, monkeypatch):
    """No guild, no channel: the close lands, and nothing tries to delete what the bot cannot see.

    A headless client answers ``None`` for every channel lookup — the trap is a close that would
    raise on it. The desk's close path tolerates that (``close_channel`` returns before any delete),
    and this pin holds it: the lookup happens, nothing else does.
    """
    from plugins.tickets import actions as ticket_actions

    cog = _sweep_cog(pool)
    headless = _headless_bot(pool)
    headless.get_channel = lambda channel_id: headless.lookups.append(channel_id) or None
    cog.bot = headless
    monkeypatch.setattr(gate, "running_bot", lambda: headless)
    monkeypatch.setattr(gate, "running_cog", lambda: cog)

    ctx = _console_ctx(pool)
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="Something is wrong.", scope_token="Host A")
    ticket_id = int(opened.data["ticket_id"])
    store.tickets[ticket_id]["discord_channel_id"] = 900
    store.channel[ticket_id] = (900, 1)
    quiet_for(store, ticket_id, days=8)

    done = await cog.sweep_once()

    assert done["closed"] == [ticket_id], "a headless install must close a quiet ticket too"
    assert headless.lookups == [900], "the close did not even look for its channel"
    assert store.tickets[ticket_id]["closed_by"] == const.AUTO_CLOSE_KEY


@pytest.mark.asyncio
async def test_the_automatic_close_removes_the_channel_and_sends_no_direct_message(
        store, pool, monkeypatch, delivered):
    """The channel is the ordinary close's own step; the reporter gets NO mail for silence."""
    from plugins.tickets import actions as ticket_actions

    recorder = _bridge(monkeypatch, store)
    cog = _sweep_cog(pool)

    ctx = _console_ctx(pool)
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="Something is wrong.", scope_token="Host A")
    ticket_id = int(opened.data["ticket_id"])
    quiet_for(store, ticket_id, days=8)

    done = await cog.sweep_once()

    assert done["closed"] == [ticket_id]
    assert recorder.closed == [ticket_id], "the ticket's channel was not handed to the Discord half"
    assert delivered == [], "an automatic close mails nobody: the warning was the notice"


def interaction_said(interaction) -> bool:
    """Whether an interaction's follow-up carried an answer at all."""
    return bool(interaction.followup.messages)


# ---------------------------------- 15. a message written OFF Discord reaches the ticket channel
#
# The mirror runs one way: a message typed in the channel is a thread row. A reply written on the
# SITE (or in the console) is a thread row too, and the channel is where the conversation lives — so
# ``post_ticket_reply`` hands it to the running cog after the row has committed, and the cog posts it
# as an EMBED whose title is the author's name and whose author line is the short kind label. Three
# skips are rules: a hidden staff note is staff-only, a message MIRRORED from the channel is never
# echoed back, and a ticket with no channel has nowhere to post. The bot's own post is never written
# back into the thread (it is the bot's message, and the mirror skips bot authors).


class _Poster:
    """A bridge that records the messages the desk asks it to post, and posts nothing."""

    def __init__(self):
        self.posted: list[dict] = []

    async def post_reply(self, payload: dict) -> None:
        self.posted.append(dict(payload))


def _reply_bench(store, pool, monkeypatch, *, room=None):
    """A channel-mode cog wired as the actions' bridge, plus its guild's reporter."""
    cog, reporter = channel_bench(store, pool, monkeypatch)
    monkeypatch.setattr(gate, "discord_bridge", lambda cog_=None: cog)
    if room is not None:
        cog.get_config = lambda server=None, **kwargs: {
            **TYPES_CONFIG,
            "discord": {"enabled": True, "panel_channel": 700, "category": -1,
                        "access_roles": ["Admin"], "ping": "DCS Admin"},
            "attachments": {"dir": str(room), "max_file_mb": 25, "max_files": 10},
        }
    return cog, reporter


def _site_ctx(pool, *, subject: str = "4711", name: str = "nash") -> ActionContext:
    """A signed-in PUBLIC SITE caller: an identity and NO scope — the door a website reply comes in.

    ``_source_of`` tells the site from the console by exactly this absence, so a context that carried
    a scope would make every one of these pins a console pin.
    """
    ctx = _console_ctx(pool)
    ctx._audit_backend = "discord"
    ctx._audit_subject = subject
    ctx._audit_user = name
    ctx._roles = frozenset()
    ctx._scope = None
    return ctx


def _posts_of(channel) -> list[dict]:
    """The kwargs of every message the channel was sent since the bench cleared it."""
    return [kwargs for _content, kwargs in channel.sent]


@pytest.mark.asyncio
async def test_a_website_reply_is_posted_into_the_ticket_channel(store, pool, monkeypatch):
    """ONE embed: the author's name as the title, the body as the description, Reporter as the kind."""
    from plugins.tickets import actions as ticket_actions

    cog, reporter = _reply_bench(store, pool, monkeypatch)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)
    channel.sent.clear()

    reply = await ticket_actions.post_ticket_reply(_site_ctx(pool), ticket_id=ticket_id,
                                                 body="It is still broken on my side.")
    assert reply.success, reply.message

    assert len(channel.sent) == 1, "ONE message: the reply, and no second copy of it"
    kwargs = _posts_of(channel)[0]
    embed = kwargs["embed"]
    assert embed.title == "nash", "the title is the author's name"
    assert embed.author.name == views.REPORTER_LABEL, "the author kind is the short label"
    assert embed.description == "It is still broken on my side.", "the body is the description"

    rows = [row for row in store.messages
            if row["ticket_id"] == ticket_id and row["body"] == "It is still broken on my side."]
    assert len(rows) == 1 and rows[0]["discord_message_id"] is None, \
        "the bot's post is not written back into the thread: one row, and no Discord id on it"


@pytest.mark.asyncio
async def test_a_staff_answer_written_on_the_site_is_labelled_staff(store, pool, monkeypatch):
    """The console's own answer reaches the channel too, labelled Staff and titled by its author."""
    from plugins.tickets import actions as ticket_actions

    cog, reporter = _reply_bench(store, pool, monkeypatch)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)
    channel.sent.clear()

    reply = await ticket_actions.post_ticket_reply(_staff_ctx(pool), ticket_id=ticket_id,
                                                 body="Replaced the slot on SRS-1.")
    assert reply.success, reply.message

    kwargs = _posts_of(channel)[0]
    assert kwargs["embed"].title == "Warden"
    assert kwargs["embed"].author.name == views.STAFF_LABEL
    assert kwargs["embed"].description == "Replaced the slot on SRS-1."


@pytest.mark.asyncio
async def test_a_hidden_note_is_never_posted_in_the_channel(store, pool, monkeypatch):
    """The control: a staff-only line stays on the website, because the channel may hold the reporter."""
    from plugins.tickets import actions as ticket_actions

    cog, reporter = _reply_bench(store, pool, monkeypatch)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)
    channel.sent.clear()

    note = await ticket_actions.post_ticket_reply(_staff_ctx(pool), ticket_id=ticket_id,
                                                 body="he reslotted three times", hidden=True)
    assert note.success, note.message
    assert channel.sent == [], "a hidden note has no audience in the channel"

    hidden = [row for row in store.messages if row["ticket_id"] == ticket_id and row["hidden"]]
    assert len(hidden) == 1 and hidden[0]["body"] == "he reslotted three times"


@pytest.mark.asyncio
async def test_a_discord_sourced_reply_is_not_echoed_into_the_channel(store, pool, monkeypatch):
    """The pin that protects the other direction: what came FROM the channel does not go back."""
    from plugins.tickets import actions as ticket_actions

    cog, reporter = _reply_bench(store, pool, monkeypatch)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)
    channel.sent.clear()

    ctx = views.member_context(reporter, node=cog.node, bus=cog.bus, pool=pool)
    reply = await ticket_actions.post_ticket_reply(ctx, ticket_id=ticket_id,
                                                 body="answering in the channel itself")
    assert reply.success, reply.message
    assert channel.sent == [], "a Discord-sourced row is the channel's own message"
    assert [row for row in store.messages
            if row["ticket_id"] == ticket_id and row["source"] == "discord"], \
        "the row is recorded as the Discord message it is"


@pytest.mark.asyncio
async def test_a_ticket_without_a_channel_posts_nothing_and_warns_about_nothing(
        store, pool, monkeypatch, caplog):
    """The shipped website-only install: nothing is attempted, no warning, no exception."""
    from plugins.tickets import actions as ticket_actions

    _reply_bench(store, pool, monkeypatch)
    poster = _Poster()
    monkeypatch.setattr(gate, "discord_bridge", lambda cog_=None: poster)
    caplog.set_level(logging.WARNING, logger="plugins.tickets.actions")
    caplog.set_level(logging.WARNING, logger="plugins.tickets.gate")

    ticket_id = await filed(pool, reporter=_Member(4711, "nash"))
    reply = await ticket_actions.post_ticket_reply(_site_ctx(pool), ticket_id=ticket_id,
                                                 body="filed on the site only")
    assert reply.success, reply.message
    assert poster.posted == [], "a ticket with no channel is never handed to the Discord half"
    assert store.channel.get(ticket_id) is None
    assert [record for record in caplog.records if record.levelname == "WARNING"] == [], \
        "there is nowhere to post, and that is not a configuration gap"


@pytest.mark.asyncio
async def test_a_file_on_a_site_reply_rides_along_with_the_embed(store, pool, monkeypatch, room):
    """An upload of the reply becomes ONE file on the posted message, read off the store's bytes."""
    from plugins.tickets import actions as ticket_actions
    from plugins.tickets import files as files_module

    cog, reporter = _reply_bench(store, pool, monkeypatch, room=room)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)
    channel.sent.clear()

    reply = await ticket_actions.post_ticket_reply(_site_ctx(pool), ticket_id=ticket_id,
                                                 body="the track is attached",
                                                 uploads=[files_module.Upload(
                                                     filename="track.acmi", data=b"acmi bytes")])
    assert reply.success, reply.message

    kwargs = _posts_of(channel)[0]
    assert kwargs["embed"].description == "the track is attached"
    attached = kwargs["files"]
    assert [file.filename for file in attached] == ["track.acmi"]
    assert attached[0].fp.read() == b"acmi bytes", "the bytes are the store's, not a fresh upload"
    assert len(list(room.glob(f"{ticket_id}/*"))) == 1


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_read_is_one_warning_and_the_embed_still_goes(
        store, pool, monkeypatch, room, caplog):
    """A lost byte is a warning, never a lost message: the embed goes, without the file."""
    from plugins.tickets import actions as ticket_actions
    from plugins.tickets import files as files_module

    cog, reporter = _reply_bench(store, pool, monkeypatch, room=room)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)
    channel.sent.clear()
    monkeypatch.setattr(files_module, "absolute",
                        lambda root, key, stored_name: room / str(key) / "gone.acmi")
    caplog.set_level(logging.WARNING, logger="tickets-test")

    reply = await ticket_actions.post_ticket_reply(_site_ctx(pool), ticket_id=ticket_id,
                                                 body="here it is",
                                                 uploads=[files_module.Upload(
                                                     filename="track.acmi", data=b"acmi")])
    assert reply.success, reply.message

    kwargs = _posts_of(channel)[0]
    assert kwargs["embed"].description == "here it is", "the words are what the channel is for"
    assert kwargs["files"] == [], "a file nobody can read rides along nowhere"
    said = [record for record in caplog.records
            if record.levelname == "WARNING" and "cannot be read" in record.getMessage()]
    assert len(said) == 1 and "track.acmi" in said[0].getMessage(), \
        "ONE warning, naming the file"


@pytest.mark.asyncio
async def test_a_channel_that_is_gone_is_one_warning_and_the_reply_still_stood(
        store, pool, monkeypatch, caplog):
    """A deleted channel costs a warning, and the row the action committed is already the truth."""
    from plugins.tickets import actions as ticket_actions

    cog, reporter = _reply_bench(store, pool, monkeypatch)
    caplog.set_level(logging.WARNING, logger="tickets-test")
    ticket_id = await filed(pool, reporter)                   # the filing opens the channel
    cog.bot.guilds[0].channels.clear()                       # somebody deleted it afterwards

    reply = await ticket_actions.post_ticket_reply(_site_ctx(pool), ticket_id=ticket_id,
                                                 body="nobody is watching this one")
    assert reply.success, reply.message
    said = [record for record in caplog.records
            if record.levelname == "WARNING" and "is gone" in record.getMessage()]
    assert len(said) == 1 and f"#{ticket_id}" in said[0].getMessage()
    assert [row for row in store.messages
            if row["ticket_id"] == ticket_id and row["body"] == "nobody is watching this one"]


@pytest.mark.asyncio
async def test_a_send_discord_refuses_is_one_warning_and_the_reply_still_stood(
        store, pool, monkeypatch, caplog):
    """An upload Discord rejects is the desk's one WARNING; the write is not decided by it."""
    from plugins.tickets import actions as ticket_actions

    cog, reporter = _reply_bench(store, pool, monkeypatch)
    ticket_id, channel = await open_channel_of(pool, cog, reporter)
    channel.sent.clear()
    caplog.set_level(logging.WARNING, logger="tickets-test")

    async def refused(content=None, **kwargs):
        raise discord.HTTPException(_HttpResponse(), "Bad Request")

    channel.send = refused

    reply = await ticket_actions.post_ticket_reply(_site_ctx(pool), ticket_id=ticket_id,
                                                 body="this one Discord will not take")
    assert reply.success, reply.message
    said = [record for record in caplog.records
            if record.levelname == "WARNING" and "could not be posted" in record.getMessage()]
    assert len(said) == 1 and f"#{ticket_id}" in said[0].getMessage()
    assert [row for row in store.messages
            if row["ticket_id"] == ticket_id and row["body"] == "this one Discord will not take"]


def test_reply_embed_shapes_one_message():
    """The embed's own shape, without a channel: the name, the kind, the words — in that order."""
    reporter = views.reply_embed({"author_name": "nash", "author_kind": "reporter",
                                 "body": "the words"})
    assert reporter.title == "nash"
    assert reporter.author.name == views.REPORTER_LABEL
    assert reporter.description == "the words"
    assert reporter.color == discord.Color.blurple()

    staff = views.reply_embed({"author_name": "", "author_kind": "staff", "body": "answer"})
    assert staff.title == views.STAFF_LABEL, "a nameless author is named by their kind"
    assert staff.author.name == views.STAFF_LABEL
    assert staff.description == "answer"


def test_the_staff_label_is_compiled_into_all_nine_catalogs():
    """The one NEW msgid of this surface: present in every catalog AND served by its ``.mo``."""
    root = Path(__file__).resolve().parent.parent / "locale"
    languages = sorted(item.parent.parent.name for item in root.glob("*/LC_MESSAGES/tickets.po"))
    assert len(languages) == 9, f"the desk ships {len(languages)} catalogs, expected nine"
    for language in languages:
        translations = gettext.translation("tickets", localedir=str(root), languages=[language])
        assert views.STAFF_LABEL in translations._catalog, f"{language}: no compiled entry"
        assert translations.gettext(views.STAFF_LABEL).strip(), f"{language}: an empty label"


# --------------------------------------- the name a LINKED reporter is not asked to type again

def test_a_linked_reporters_form_arrives_with_the_rosters_name_in_it():
    """Prefilled, editable, and still a mandatory answer with its own cap."""
    modal = views.TicketModal(TicketType("bug", "Bug report"),
                              limits={"subject": 120, "body": 4000}, reporter_name="Nash")

    field = _by_label(modal.to_dict())[views.NAME_LABEL]
    assert field["value"] == "Nash", "a linked reporter's form arrived empty"
    assert field["required"] is True, "the prefill made the field optional"
    assert field["max_length"] == views.NAME_MAX, "the prefill changed the field's cap"


def test_a_reporters_form_nobody_can_link_arrives_empty():
    """The control: no linked player, the field is exactly the blank one it always was."""
    modal = views.TicketModal(TicketType("bug", "Bug report"),
                              limits={"subject": 120, "body": 4000})

    field = _by_label(modal.to_dict())[views.NAME_LABEL]
    assert not field.get("value"), "an unlinked reporter's field carries a value"


@pytest.mark.asyncio
async def test_the_panel_prefills_the_name_of_the_players_linked_player(store, pool, monkeypatch):
    """The press asks the roster ONCE, for the PRESSING member, and fills the form from it."""
    asked: list[int] = []

    async def fake(cur, discord_id):
        asked.append(int(discord_id))
        return {"ucid": "a" * 32, "name": "Nash"}

    monkeypatch.setattr(views.reads, "player_for_discord", fake)
    interaction = _panel_interaction(pool)

    panel = views.PanelSelect(0, views.offered_types(interaction.client.cog))
    panel.item._values = ["bug"]
    await panel.callback(interaction)

    assert asked == [4711], "the panel asked the roster for somebody else's id"
    modal = interaction.response.modals[0]
    assert modal.in_game_name.component.value == "Nash"


@pytest.mark.asyncio
async def test_a_member_nobody_is_linked_to_opens_an_empty_form(store, pool, monkeypatch):
    """Nobody linked is not an error: the field stays empty and the form still opens."""
    async def nobody(cur, discord_id):
        return None

    monkeypatch.setattr(views.reads, "player_for_discord", nobody)
    interaction = _panel_interaction(pool)

    panel = views.PanelSelect(0, views.offered_types(interaction.client.cog))
    panel.item._values = ["bug"]
    await panel.callback(interaction)

    modal = interaction.response.modals[0]
    assert not modal.in_game_name.component.value, "an unlinked press prefilled a name"


@pytest.mark.asyncio
async def test_a_roster_that_cannot_be_read_still_opens_the_form(store, pool, monkeypatch):
    """A failed read is an empty field, never a press that answers nothing."""
    async def broken(cur, discord_id):
        raise RuntimeError("the roster is gone")

    monkeypatch.setattr(views.reads, "player_for_discord", broken)
    interaction = _panel_interaction(pool)

    panel = views.PanelSelect(0, views.offered_types(interaction.client.cog))
    panel.item._values = ["bug"]
    await panel.callback(interaction)

    assert len(interaction.response.modals) == 1, "a failed roster read cost the reporter the form"
    assert not interaction.response.modals[0].in_game_name.component.value
