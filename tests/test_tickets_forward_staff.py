"""Forwarding a ticket, the staff roster a forward is picked from, and the reads beside them.

Pinned here, against the same stateful double ``tests/test_tickets_actions.py`` drives:

* ``forward_ticket`` moves the RESPONSIBLE member — the accepted stamp ``accepted_by``/
  ``accepted_at``, not a second field beside it — and leaves the old name only in the audit entry
  and in the thread's own history; a reporter is refused with the policy's sentence, and a closed
  ticket and an ``open`` one (nobody has answered yet) each earn a sentence of their own;
* the move is ONE conditional statement under the ticket's row lock, so the double asserts the
  clause ``AND closed_at IS NULL`` rather than the statement's prefix;
* ``ticket_staff`` answers the members of the role that owns the ticket's queue through the BOT's
  object model (``DummyBot``/``DummyGuild`` — no Discord, no REST), answers ``[]`` for every empty
  case (no bot, no such role, a role nobody holds) as a SUCCESS, and refuses a reporter and a
  settled ticket;
* ``list_tickets`` carries the working states together (``statuses=("open", "accepted")``) and
  searches the reporter's name, Discord id and UCID with ONE bound term whose own ``%`` and ``_``
  are literals, never wildcards;
* ``resolution_hidden`` is stamped by the close itself: the reporter's audience loses the
  ``resolution`` key while staff keep it, and the frozen transcript and the live thread — one
  audience function — agree.

THE DOUBLE IS NOT A DATABASE: it models the statements' semantics, and the SQL text itself is
replayed by a real server only on a live install (see the module docstring of
``tests/test_tickets_actions.py``).
"""
from __future__ import annotations

import importlib
from typing import Any

import pytest

from core.actions import (
    ACTION_KIND_READ,
    ACTION_KIND_WRITE,
    TRANSPORT_PLUGIN,
    action_registry,
    kind_of,
)
import plugins.tickets.actions as ticket_actions
from plugins.tickets import policy
from plugins.tickets.const import MAX_PAGE, STATUSES
from services.bot.dummy import DummyBot, DummyGuild, DummyMember, DummyRole
from test_tickets_actions import (  # noqa: F401 - fixtures imported on purpose
    bot,
    config,
    fleet,
    make_ctx,
    open_one,
    pool,
    reporter,
    staff,
    store,
)

#: The two actions this slice adds, by the kind each declares.
NEW_WRITES = ("forward_ticket",)
NEW_READS = ("ticket_staff",)


# ------------------------------------------------------------------------- the headless bot

class _NoRest:
    """Anything a Discord REST call would reach for — touching it is the failure, not a no-op."""

    def __getattr__(self, item):
        raise AssertionError(f"ticket_staff reached for a Discord REST path: {item}")


async def _forbidden(*args, **kwargs):
    raise AssertionError("ticket_staff reached for a Discord REST path: fetch_member")


def dummy_bot(roles: dict[str, list[str]]) -> DummyBot:
    """A headless bot whose ONE guild holds *roles* → member names, built without a gateway.

    ``DummyBot.__init__`` needs a node and a live ``ServiceBus``, so the double is allocated bare and
    given only what the roster reads: ``guilds``, each guild's ``roles``, and each role's ``members``.
    The guild carries NO ``fetch_members`` at all — a headless install has no member list to ask for,
    which is exactly the ``hasattr`` the roster detects. Every REST-shaped attribute that does exist
    is armed to explode, so a read that took one fails loudly.
    """
    guild = DummyGuild.__new__(DummyGuild)
    guild._id = 1
    guild._name = "Test Guild"
    guild._roles = {}
    guild._members = {}
    for role_name, members in roles.items():
        role = DummyRole(role_name)
        for name in members:
            member = DummyMember(name, name=name)
            member._roles[role_name] = role
            role._members[name] = member
            guild._members[name] = member
        guild._roles[role_name] = role
    guild.fetch_member = _forbidden
    bot = DummyBot.__new__(DummyBot)
    bot.guilds = [guild]
    bot.http = _NoRest()
    bot.fetch_user = _forbidden
    return bot


class _LiveGuild:
    """A guild with a member LIST to ask for: ``role.members`` is empty until the list is requested.

    That is the live guild's shape — discord.py keeps only the client in its member cache until the
    cache is filled — so the roster must ask, and this double counts how often it does.
    """

    def __init__(self, roles: dict[str, list[DummyMember]]):
        self._id = 42
        self._roles = {name: DummyRole(name) for name in roles}
        self._people = roles
        self.fetches = 0

    @property
    def id(self) -> int:
        return self._id

    @property
    def roles(self) -> list[DummyRole]:
        return list(self._roles.values())

    def fetch_members(self, *, limit=None):
        """The members as an async iterator, filling the cache on the way — discord.py's shape."""
        self.fetches += 1

        async def walk():
            for name, members in self._people.items():
                role = self._roles[name]
                for member in members:
                    member._roles.setdefault(name, role)
                    role._members[member.id] = member
                    yield member

        return walk()


def live_bot(roles: dict[str, list[DummyMember]], *, bot_user_id: Any = None) -> tuple[DummyBot,
                                                                                   _LiveGuild]:
    """A bot whose ONE guild has a member list to request, plus that guild."""
    guild = _LiveGuild(roles)
    bot = DummyBot.__new__(DummyBot)
    bot.guilds = [guild]
    bot.user = DummyMember(str(bot_user_id)) if bot_user_id is not None else None
    return bot, guild


@pytest.fixture(autouse=True)
def cold_roster_cache():
    """Every pin starts with no fetched guild: the member-list cache is process state."""
    ticket_actions._ROSTER_FETCHED.clear()
    yield
    ticket_actions._ROSTER_FETCHED.clear()


async def await_open(pool, bot, *, scope_token: str | None = "Host A",
                     subject: str = "SRS-1") -> int:
    """One freshly filed ticket — nobody has answered it, so it has no responsible member."""
    return await open_one(pool, bot, scope_token=scope_token, subject=subject)


async def answered(pool, bot, *, scope_token: str | None = "Host A", subject: str = "SRS-1") -> int:
    """One ticket a staff member has already replied to, so ``status`` is ``accepted``."""
    ticket_id = await await_open(pool, bot, scope_token=scope_token, subject=subject)
    reply = await ticket_actions.post_ticket_reply(staff(pool), ticket_id=ticket_id,
                                                   body="On it.")
    assert reply.success, reply.message
    return ticket_id


@pytest.mark.asyncio
async def test_the_two_new_actions_are_registered_under_their_bare_names():
    importlib.import_module("plugins.tickets.actions")
    installed = action_registry()
    for name in NEW_WRITES + NEW_READS:
        assert name in installed, f"{name} is not in the action registry"
        assert installed[name].__qualname__ == name
        assert installed[name].__module__ == "plugins.tickets.actions"
    for name in NEW_WRITES:
        assert kind_of(name) == ACTION_KIND_WRITE
    for name in NEW_READS:
        assert kind_of(name) == ACTION_KIND_READ


@pytest.mark.asyncio
async def test_forward_moves_the_responsible_member_and_stamps_the_time(pool, store, bot, config):
    ticket_id = await answered(pool, bot)
    row = store.tickets[ticket_id]
    assert row["accepted_by"] == "Special K"
    accepted_at = row["accepted_at"]

    result = await ticket_actions.forward_ticket(staff(pool), ticket_id=ticket_id,
                                                 to_key="discord:222", to_name="Deputy Dan")

    assert result.success, result.message
    assert row["accepted_by"] == "Deputy Dan"
    assert row["accepted_at"] is not None and row["accepted_at"] != accepted_at
    assert result.data["accepted_from"] == "Special K"
    assert result.data["accepted_by"] == "Deputy Dan"


@pytest.mark.asyncio
async def test_the_forward_names_the_holder_the_lock_found_as_the_one_it_displaced(
        pool, store, bot, config):
    """The predecessor is the LOCKED row's name, never the fetch made before the wait.

    A forward that waited on another one lands on a row the winner already moved. Naming the
    pre-lock holder would credit this move with displacing somebody it never touched. The double
    cannot race, so the two fetches are seeded with different names and the audit must carry the
    one the lock answered.
    """
    ticket_id = await answered(pool, bot)
    assert store.tickets[ticket_id]["accepted_by"] == "Special K"

    def the_winner_committed(store_):
        # what a waiting FOR UPDATE finds on its return: the racing forward already moved the row
        store_.tickets[ticket_id]["accepted_by"] = "Racing Rob"

    store.on_lock = the_winner_committed
    result = await ticket_actions.forward_ticket(staff(pool), ticket_id=ticket_id,
                                                 to_key="discord:222", to_name="Deputy Dan")

    assert result.success, result.message
    assert result.data["accepted_from"] == "Racing Rob", \
        "the forward credits itself with displacing the pre-lock holder"
    assert store.tickets[ticket_id]["accepted_by"] == "Deputy Dan"
    audited = [entry[0] for entry in bot.entries if "forwarded ticket" in entry[0]]
    assert audited, "the forward was not audited"
    assert "Racing Rob" in audited[-1] and "Special K" not in audited[-1], audited[-1]


@pytest.mark.asyncio
async def test_the_old_name_lives_on_in_the_audit_and_the_thread_only(pool, store, bot, config):
    """The row holds ONE responsible member: the move rewrites it instead of adding a second."""
    ticket_id = await answered(pool, bot)
    assert (await ticket_actions.forward_ticket(staff(pool), ticket_id=ticket_id,
                                                to_key="discord:222",
                                                to_name="Deputy Dan")).success

    audit_events = [entry[0] for entry in bot.entries]
    forward_events = [event for event in audit_events if "forwarded ticket" in event]
    assert forward_events, f"the forward was not audited: {audit_events}"
    assert "Deputy Dan" in forward_events[-1] and "Special K" in forward_events[-1]

    moves = [message for message in store.messages_of(ticket_id)
             if message["author_kind"] == "system"]
    assert len(moves) == 1
    assert moves[0]["body"] == "Responsibility moved to Deputy Dan."
    assert moves[0]["hidden"] is False


@pytest.mark.asyncio
async def test_the_reporter_is_told_who_holds_the_ticket(pool, store, bot, config):
    ticket_id = await answered(pool, bot)
    assert (await ticket_actions.forward_ticket(staff(pool), ticket_id=ticket_id,
                                                to_key="discord:222",
                                                to_name="Deputy Dan")).success
    mine = await ticket_actions.get_ticket(reporter(pool), ticket_id=ticket_id)
    assert mine.success, mine.message
    assert any(row["body"] == "Responsibility moved to Deputy Dan."
               for row in mine.data["messages"])


@pytest.mark.asyncio
async def test_a_reporter_cannot_forward_their_own_ticket(pool, store, bot, config):
    ticket_id = await answered(pool, bot)
    result = await ticket_actions.forward_ticket(reporter(pool), ticket_id=ticket_id,
                                                 to_key="discord:222", to_name="Deputy Dan")
    assert not result.success
    assert result.message == policy.TICKET_NOT_FOUND
    assert store.tickets[ticket_id]["accepted_by"] == "Special K"


@pytest.mark.asyncio
async def test_a_closed_ticket_cannot_be_forwarded(pool, store, bot, config):
    ticket_id = await answered(pool, bot)
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id,
                                              resolution="Done.")).success
    result = await ticket_actions.forward_ticket(staff(pool), ticket_id=ticket_id,
                                                 to_key="discord:222", to_name="Deputy Dan")
    assert not result.success
    assert result.message == f"Ticket #{ticket_id} is already closed."
    assert store.tickets[ticket_id]["accepted_by"] == "Special K"
    assert not [message for message in store.messages_of(ticket_id)
                if message["author_kind"] == "system"]


@pytest.mark.asyncio
async def test_an_open_ticket_has_no_responsible_member_to_move(pool, store, bot, config):
    ticket_id = await await_open(pool, bot)
    result = await ticket_actions.forward_ticket(staff(pool), ticket_id=ticket_id,
                                                 to_key="discord:222", to_name="Deputy Dan")
    assert not result.success
    assert result.message == f"Ticket #{ticket_id} has no responsible member yet."
    assert store.tickets[ticket_id]["accepted_by"] is None


@pytest.mark.asyncio
async def test_forwarding_needs_a_target(pool, store, bot, config):
    ticket_id = await answered(pool, bot)
    result = await ticket_actions.forward_ticket(staff(pool), ticket_id=ticket_id,
                                                 to_key="", to_name="")
    assert not result.success
    assert result.message == "A ticket can only be forwarded to a member of its queue."
    assert store.tickets[ticket_id]["accepted_by"] == "Special K"


@pytest.mark.asyncio
async def test_a_wrong_transport_cannot_forward(pool, store, bot, config):
    """The REST surface carries no person: a forward from it is refused before anything is read."""
    ticket_id = await answered(pool, bot)
    rest = make_ctx(pool, transport=TRANSPORT_PLUGIN, backend="", subject="")
    result = await ticket_actions.forward_ticket(rest, ticket_id=ticket_id,
                                                 to_key="discord:222", to_name="Deputy Dan")
    assert not result.success
    assert store.tickets[ticket_id]["accepted_by"] == "Special K"


# ------------------------------------------------------------------ 2. the staff roster

@pytest.mark.asyncio
async def test_the_roster_is_the_queue_role_through_the_bot_object_model(pool, store, bot, config,
                                                                        monkeypatch):
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: dummy_bot({
        "Host A": ["111", "222"],
        "Host B": ["333"],
    }))
    ticket_id = await answered(pool, bot, scope_token="Host A")

    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert result.success, result.message
    assert result.data["staff"] == [
        {"key": "discord:111", "name": "111"},
        {"key": "discord:222", "name": "222"},
    ]


@pytest.mark.asyncio
async def test_the_untagged_bucket_is_served_by_the_cluster_staff_roles(pool, store, bot, config,
                                                                       monkeypatch):
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: dummy_bot({
        "Admin": ["999"],
        "DCS Admin": ["111"],
        "Player": ["555"],
    }))
    ticket_id = await answered(pool, bot, scope_token=None)

    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert result.success, result.message
    assert [entry["key"] for entry in result.data["staff"]] == ["discord:111", "discord:999"]


@pytest.mark.asyncio
async def test_an_empty_roster_is_a_successful_answer(pool, store, bot, config, monkeypatch):
    """No bot is not an error: a picker with nothing in it renders from a success."""
    ticket_id = await answered(pool, bot)
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: None)
    none = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)
    assert none.success, none.message
    assert none.data["staff"] == []


@pytest.mark.asyncio
async def test_a_role_with_nobody_in_it_answers_an_empty_roster(pool, store, bot, config,
                                                                monkeypatch):
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: dummy_bot({"Host A": []}))
    ticket_id = await answered(pool, bot)
    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)
    assert result.success
    assert result.data["staff"] == []


@pytest.mark.asyncio
async def test_a_queue_no_role_answers_to_answers_an_empty_roster(pool, store, bot, config,
                                                                  monkeypatch):
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: dummy_bot({"Host B": ["333"]}))
    ticket_id = await answered(pool, bot)
    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)
    assert result.success
    assert result.data["staff"] == []


@pytest.mark.asyncio
async def test_the_roster_refuses_an_open_ticket_in_the_forward_s_own_words(pool, store, bot, config,
                                                                           monkeypatch):
    """A ticket nobody has answered has no successor: the picker refuses it, the forward agrees.

    Answering a roster here would offer a member the write then refuses — a pick that cannot land.
    """
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: dummy_bot({"Host A": ["111"]}))
    ticket_id = await await_open(pool, bot)
    refused = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)
    assert not refused.success
    forward = await ticket_actions.forward_ticket(staff(pool), ticket_id=ticket_id,
                                                  to_key="discord:111", to_name="111")
    assert refused.message == forward.message == (
        f"Ticket #{ticket_id} has no responsible member yet.")

    answered_id = await answered(pool, bot, subject="being worked")
    roster = await ticket_actions.ticket_staff(staff(pool), ticket_id=answered_id)
    assert roster.success, roster.message
    assert [entry["key"] for entry in roster.data["staff"]] == ["discord:111"]


@pytest.mark.asyncio
async def test_the_roster_refuses_a_reporter_and_a_settled_ticket(pool, store, bot, config,
                                                                  monkeypatch):
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: dummy_bot({"Host A": ["111"]}))
    ticket_id = await answered(pool, bot)
    assert (await ticket_actions.ticket_staff(reporter(pool),
                                              ticket_id=ticket_id)).message == policy.TICKET_NOT_FOUND
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id,
                                              resolution="Done.")).success
    closed = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)
    assert not closed.success
    assert closed.message == f"Ticket #{ticket_id} is already closed."


# ------------------------------------------- 2b. the LIVE guild: the member cache is not the roster

@pytest.mark.asyncio
async def test_the_guild_member_list_is_requested_and_its_people_are_the_roster(
        pool, store, bot, config, monkeypatch):
    """``role.members`` is empty until the list is asked for — asking is what fills it.

    This is the live guild's shape: discord.py's member cache holds the client and nobody else until
    ``fetch_members`` walks the guild, so a roster read that trusts the cache answers the bot alone.
    """
    live, guild = live_bot({"Host A": [DummyMember("111", name="Alice"),
                                       DummyMember("222", name="Bob"),
                                       DummyMember("333", name="Cleo")]})
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: live)
    ticket_id = await answered(pool, bot)

    assert [role.members for role in guild.roles] == [[]], "the double starts with an empty cache"

    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert result.success, result.message
    assert [entry["key"] for entry in result.data["staff"]] == \
        ["discord:111", "discord:222", "discord:333"]
    assert guild.fetches == 1, "one render asks for the member list exactly once"


@pytest.mark.asyncio
async def test_the_member_list_is_requested_at_most_once_per_minute(pool, store, bot, config,
                                                                    monkeypatch):
    """The roster is a page's picker: two renders in a row cost ONE Discord call, not two."""
    live, guild = live_bot({"Host A": [DummyMember("111", name="Alice")]})
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: live)
    ticket_id = await answered(pool, bot)

    first = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)
    second = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert [entry["key"] for entry in first.data["staff"]] == ["discord:111"]
    assert [entry["key"] for entry in second.data["staff"]] == ["discord:111"]
    assert guild.fetches == 1, "the member list was requested once per render instead of per minute"


@pytest.mark.asyncio
async def test_a_bot_and_the_client_itself_are_never_candidates(pool, store, bot, config,
                                                                monkeypatch):
    """A ticket cannot be handed to a bot, and the client's own user is the client."""
    machine = DummyMember("777", name="Ticketbot")
    machine.bot = True
    itself = DummyMember("999", name="DCSServerBot")
    live, _guild = live_bot({"Host A": [machine, itself, DummyMember("111", name="Alice")]},
                            bot_user_id=999)
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: live)
    ticket_id = await answered(pool, bot)

    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert result.success, result.message
    assert [entry["key"] for entry in result.data["staff"]] == ["discord:111"]


@pytest.mark.asyncio
async def test_a_guild_that_refuses_its_member_list_answers_an_empty_roster(
        pool, store, bot, config, monkeypatch, caplog):
    """No intent, a rate limit, a dead connection: an EMPTY roster and ONE warning, not a hang."""
    live, guild = live_bot({"Host A": [DummyMember("111", name="Alice")]})

    def refuse(*args, **kwargs):
        raise RuntimeError("Missing Access")

    guild.fetch_members = refuse
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: live)
    ticket_id = await answered(pool, bot)

    with caplog.at_level("WARNING", logger="plugins.tickets.actions"):
        result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert result.success, "a refused member list must not become a refused page"
    assert result.data["staff"] == []
    warnings = [record for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1, [record.message for record in warnings]


@pytest.mark.asyncio
async def test_the_untagged_roster_reads_the_bot_s_own_role_values_not_their_names(
        pool, store, bot, config, monkeypatch):
    """``bot.yaml`` may name Admin by ROLE ID: the roster reads ``bot.roles``' VALUES, never the key.

    A bot configured with numeric role ids (``roles: {Admin: [4242]}``) grants staff to the role with
    that id. The cluster staff ROLE NAMES are only the default those lists ship with, so a roster
    built from ``("Admin", "DCS Admin")`` alone would find nobody on such an install.
    """
    guild = DummyGuild.__new__(DummyGuild)
    guild._id = 7
    guild._name = "Numeric Guild"
    guild._roles = {}
    guild._members = {}
    role = DummyRole(4242)
    member = DummyMember("555", name="Ada")
    member._roles[4242] = role
    role._members["555"] = member
    guild._roles[4242] = role
    guild._members["555"] = member

    class _NumericBot(DummyBot):
        @property
        def roles(self):
            return {"Admin": [4242], "DCS Admin": []}

    numeric = _NumericBot.__new__(_NumericBot)
    numeric.guilds = [guild]
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: numeric)
    ticket_id = await answered(pool, bot, scope_token=None)

    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert result.success, result.message
    assert [entry["key"] for entry in result.data["staff"]] == ["discord:555"]


@pytest.mark.asyncio
async def test_a_role_the_bot_can_resolve_is_answered_without_scanning_the_guild(
        pool, store, bot, config, monkeypatch):
    """The bot's own resolver is asked FIRST: a guild whose roles are not enumerable still answers."""
    role_object = DummyRole("Host A")
    member = DummyMember("111", name="Alice")
    member._roles["Host A"] = role_object
    role_object._members["111"] = member

    class _NoRoleList:
        """A guild that answers a member list but cannot enumerate its roles."""

        _id = 9
        roles: tuple = ()

        def fetch_members(self, *, limit=None):
            async def walk():
                yield member
            return walk()

    class _ResolvingBot(DummyBot):
        def get_role(self, role):
            return role_object if str(role) in ("Host A",) else None

    resolving = _ResolvingBot.__new__(_ResolvingBot)
    resolving.guilds = [_NoRoleList()]
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: resolving)
    ticket_id = await answered(pool, bot, scope_token="Host A")

    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert result.success, result.message
    assert [entry["key"] for entry in result.data["staff"]] == ["discord:111"]


@pytest.mark.asyncio
async def test_the_headless_guild_has_no_member_list_to_ask_for(pool, store, bot, config,
                                                                monkeypatch):
    """The dummy guild answers ``role.members`` itself and carries nothing to fetch."""
    headless = dummy_bot({"Host A": ["111", "222"]})
    assert not hasattr(headless.guilds[0], "fetch_members"), \
        "the headless double must have no member list, or this pin proves nothing"
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: headless)
    ticket_id = await answered(pool, bot)

    result = await ticket_actions.ticket_staff(staff(pool), ticket_id=ticket_id)

    assert result.success, result.message
    assert [entry["key"] for entry in result.data["staff"]] == ["discord:111", "discord:222"]


# -------------------------------------------------------- 3. one page of both working states

@pytest.mark.asyncio
async def test_the_working_states_are_read_as_one_page(pool, store, bot, config):
    open_one_id = await await_open(pool, bot, subject="still filed")
    accepted_id = await answered(pool, bot, subject="being worked")
    closed_id = await answered(pool, bot, subject="settled")
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=closed_id,
                                              resolution="Done.")).success

    page = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"))

    assert page.success, page.message
    ids = {row["id"] for row in page.data["tickets"]}
    assert ids == {open_one_id, accepted_id}
    assert closed_id not in ids
    assert page.data["statuses"] == ["open", "accepted"]
    assert page.data["status"] is None


@pytest.mark.asyncio
async def test_one_status_still_reads_exactly_as_before(pool, store, bot, config):
    await await_open(pool, bot, subject="still filed")
    accepted_id = await answered(pool, bot, subject="being worked")
    page = await ticket_actions.list_tickets(staff(pool), status="accepted")
    assert page.success
    assert [row["id"] for row in page.data["tickets"]] == [accepted_id]
    assert page.data["status"] == "accepted"
    assert page.data["statuses"] is None


@pytest.mark.asyncio
async def test_an_unknown_status_in_the_several_state_read_is_refused(pool, store, bot, config):
    result = await ticket_actions.list_tickets(staff(pool), statuses=("open", "pending"))
    assert not result.success
    assert result.message == "Unknown ticket status 'pending'."


@pytest.mark.asyncio
async def test_a_search_matches_a_name_an_id_and_a_ucid(pool, store, bot, config):
    """Three identifiers, three cases, ONE bound term — the reporter is found whatever is typed."""
    for name, discord_id, ucid in (("Alice Anders", 123456789, "ucid-alpha"),
                                   ("Bob Barker", 987654321, "ucid-bravo"),
                                   ("Cleo Cruz", 555555555, "ucid-charlie")):
        ctx = make_ctx(pool, backend="discord", subject=str(discord_id), display=name)
        opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject=f"from {name}",
                                                  body="Please look.", scope_token="Host A")
        assert opened.success, opened.message
        store.tickets[int(opened.data["ticket_id"])]["reporter_ucid"] = ucid

    by_name = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                                query="barker")
    assert [row["reporter_name"] for row in by_name.data["tickets"]] == ["Bob Barker"]

    by_id = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                              query="555555555")
    assert [row["reporter_name"] for row in by_id.data["tickets"]] == ["Cleo Cruz"]

    by_ucid = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                                query="ucid-bravo")
    assert [row["reporter_name"] for row in by_ucid.data["tickets"]] == ["Bob Barker"]


@pytest.mark.asyncio
async def test_a_search_term_is_never_a_wildcard(pool, store, bot, config):
    """``%`` and ``_`` a caller typed are LITERAL: a search for one must not answer the whole page."""
    for name in ("100% Bob", "Bob Plain", "a_b Carol", "axb Carol"):
        ctx = make_ctx(pool, backend="local", subject=name, display=name)
        opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject=f"from {name}",
                                                  body="Please look.", scope_token="Host A")
        assert opened.success, opened.message

    percent = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                                query="%")
    assert [row["reporter_name"] for row in percent.data["tickets"]] == ["100% Bob"]

    underscore = await ticket_actions.list_tickets(staff(pool), statuses=("open", "accepted"),
                                                   query="_")
    assert [row["reporter_name"] for row in underscore.data["tickets"]] == ["a_b Carol"]


# ------------------------------------------------- 4. the closure message and its audience

@pytest.mark.asyncio
async def test_a_hidden_resolution_never_reaches_the_reporter(pool, store, bot, config):
    ticket_id = await answered(pool, bot)
    closed = await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id,
                                               resolution="internal words",
                                               resolution_hidden=True)
    assert closed.success, closed.message
    assert closed.data["resolution_hidden"] is True
    assert store.tickets[ticket_id]["resolution_hidden"] is True

    mine = await ticket_actions.ticket_transcript(reporter(pool), ticket_id=ticket_id)
    assert mine.success, mine.message
    assert "resolution" not in (mine.data["ticket"] or {})

    theirs = await ticket_actions.ticket_transcript(staff(pool), ticket_id=ticket_id)
    assert theirs.success
    assert theirs.data["ticket"]["resolution"] == "internal words"


@pytest.mark.asyncio
async def test_the_default_close_keeps_the_resolution_with_the_reporter(pool, store, bot, config):
    ticket_id = await answered(pool, bot)
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id,
                                              resolution="Fixed it.")).success
    assert store.tickets[ticket_id]["resolution_hidden"] is False
    mine = await ticket_actions.ticket_transcript(reporter(pool), ticket_id=ticket_id)
    assert mine.data["ticket"]["resolution"] == "Fixed it."


@pytest.mark.asyncio
async def test_the_frozen_record_and_the_live_thread_agree(pool, store, bot, config):
    """ONE audience function: a closed record is no more generous than the live rows it froze."""
    ticket_id = await answered(pool, bot)
    assert (await ticket_actions.close_ticket(staff(pool), ticket_id=ticket_id,
                                              resolution="internal words",
                                              resolution_hidden=True)).success

    frozen = await ticket_actions.ticket_transcript(reporter(pool), ticket_id=ticket_id)
    live = await ticket_actions.get_ticket(reporter(pool), ticket_id=ticket_id)
    assert frozen.data["frozen"] is True
    assert frozen.data["ticket"].get("resolution") is None
    assert "resolution" not in frozen.data["ticket"]
    assert "resolution" not in (live.data["ticket"] or {})

    frozen_staff = await ticket_actions.ticket_transcript(staff(pool), ticket_id=ticket_id)
    live_staff = await ticket_actions.get_ticket(staff(pool), ticket_id=ticket_id)
    assert frozen_staff.data["ticket"]["resolution"] == "internal words"
    assert live_staff.data["ticket"]["resolution"] == "internal words"


# ------------------------------------- 5. the chip figures are counts, never the page window

def _seed(store, *, status: str, count: int, first_id: int,
          scope_token: str = "Host A") -> None:
    """*count* tickets of ONE status written straight into the store, ids from *first_id*."""
    for offset in range(count):
        ticket_id = store.add_ticket("bug", scope_token, None, None,
                                     f"seeded {first_id + offset}",
                                     f"discord:{first_id + offset}", first_id + offset,
                                     f"Reporter {first_id + offset}", None)
        store.tickets[ticket_id]["status"] = status
        if status == "closed":
            store.tickets[ticket_id]["closed_at"] = "2026-01-02T00:00:00"


@pytest.mark.asyncio
async def test_the_figures_state_the_desk_not_the_page_window(pool, store, config):
    """250 open, 3 accepted, 1 closed: the figures read 250/3/1/254 while the rows stop at 200."""
    _seed(store, status="open", count=250, first_id=1000)
    _seed(store, status="accepted", count=3, first_id=2000)
    _seed(store, status="closed", count=1, first_id=3000)

    page = await ticket_actions.list_tickets(staff(pool), statuses=list(STATUSES),
                                             limit=MAX_PAGE, counts=True)

    assert page.success, page.message
    assert page.data["counts"] == {"open": 250, "accepted": 3, "closed": 1, "all": 254}
    assert len(page.data["tickets"]) == MAX_PAGE, "the rows are one page, not the whole desk"


@pytest.mark.asyncio
async def test_the_figures_are_additive_for_a_caller_that_does_not_ask(pool, store, config):
    """The key arrives only when asked for: every existing caller's payload is unchanged."""
    _seed(store, status="open", count=3, first_id=1000)
    plain = await ticket_actions.list_tickets(staff(pool), statuses=list(STATUSES),
                                             limit=MAX_PAGE)
    assert "counts" not in plain.data
    asked = await ticket_actions.list_tickets(staff(pool), statuses=list(STATUSES),
                                             limit=MAX_PAGE, counts=True)
    assert asked.data["counts"] == {"open": 3, "accepted": 0, "closed": 0, "all": 3}


@pytest.mark.asyncio
async def test_the_figures_obey_the_scope(pool, store, config):
    """A staffer of one queue counts that queue's tickets and no one else's."""
    _seed(store, status="open", count=250, first_id=1000)
    _seed(store, status="open", count=5, first_id=4000, scope_token="Host B")

    page = await ticket_actions.list_tickets(staff(pool), statuses=list(STATUSES),
                                             limit=MAX_PAGE, counts=True)

    assert page.success, page.message
    assert page.data["counts"] == {"open": 250, "accepted": 0, "closed": 0, "all": 250}
    assert {row["scope_token"] for row in page.data["tickets"]} == {"Host A"}


@pytest.mark.asyncio
async def test_an_empty_desk_answers_four_zeros_and_no_rows(pool, store, config):
    """No ticket at all: every key is present and 0, and the list is empty — never a missing key."""
    page = await ticket_actions.list_tickets(staff(pool), statuses=list(STATUSES), counts=True)
    assert page.success, page.message
    assert page.data["counts"] == {"open": 0, "accepted": 0, "closed": 0, "all": 0}
    assert page.data["tickets"] == []
