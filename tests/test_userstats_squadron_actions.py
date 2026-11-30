"""The console's squadron writes at their own seam.

One section per rule the actions own:

* the DOOR: a non-console transport and a caller without the role are refused, and neither writes a
  single statement — a MANAGER's scope grants nothing here either;
* CREATE: the row is written once with its optional Discord ids, a named CO becomes a member with
  the CO rank in the same call, a name the table already holds is refused, a commander already in
  another squadron KEEPS that seat and takes the new one, and an unknown UCID / a too-long name
  writes nothing;
* ASSIGN: the roster row and ``co_ucid`` move together, a promotion from XO clears ``xo_ucid``, the
  command rank is a closed pair, and a player in another squadron gains the seat beside that one;
  a NON-member is refused: a command post is only ever given to a seat the squadron already holds;
* UPDATE: the label, note, image and both Discord references are written; an empty name, a name
  another squadron holds and a non-absolute image URL are refused and leave the row alone;
* CLEAR: an emptied post loses its column and its holder's roster rank in one call; a post nobody
  holds is a success that writes nothing, and an unknown rank is refused before any statement;
* DELETE: the row goes and the roster follows through the schema's cascade — one statement here;
* MEMBERS: a known UCID is added as a plain seat, a duplicate add is a success that writes nothing,
  a removal deletes the row and leaves CO/XO to ``trg_clear_co_xo``;
* LOCK: the boolean round-trips and an unknown id is refused;
* the audit: every accepted write and every refusal records exactly one entry;
* the SCHEMA: a fresh install keeps the composite key and carries no one-squadron index, and the
  image column is NOT NULL on both the fresh and the upgraded path.
"""
from __future__ import annotations

import re
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
USERSTATS_TABLES = REPO / "plugins" / "userstats" / "db" / "tables.sql"

from core.actions import ActionContext, TRANSPORT_DISCORD, TRANSPORT_WEB
from plugins.userstats.actions import (ALREADY_MEMBER, CAPABILITY_REFUSAL, CONSOLE_ONLY,
                                       DB_UNAVAILABLE, DUPLICATE_NAME, IMAGE_REFUSAL, NAME_REFUSAL,
                                       NOT_A_MEMBER, NOT_ON_ROSTER, POST_EMPTY, RANK_REFUSAL,
                                       UCID_REFUSAL, UNKNOWN_PLAYER, UNKNOWN_SQUADRON,
                                       add_squadron_member, assign_squadron_commander,
                                       clear_squadron_post, create_squadron, delete_squadron,
                                       list_squadron_members, list_squadrons, lock_squadron,
                                       remove_squadron_member, update_squadron)

CO = "a1b2c3d4" * 4
XO = "b1c2d3e4" * 4
OTHER = "c1d2e3f4" * 4


# --------------------------------------------------------------------------- the doubles

class _Cursor:
    def __init__(self, store, rows, rowcount=-1):
        self._store = store
        self._rows = list(rows)
        self.rowcount = rowcount

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return list(self._rows)


class _Conn:
    def __init__(self, store):
        self._store = store

    async def execute(self, statement, params=None):
        self._store.statements.append((" ".join(statement.split()), params))
        rows, rowcount = self._store.run(" ".join(statement.split()), params)
        return _Cursor(self._store, rows, rowcount)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Store:
    """An ``apool`` double over ``players``, ``squadrons`` and ``squadron_members``.

    The roster is a SET of seats — ``player ucid -> {squadron id: rank}`` — because the table's key
    is ``(squadron_id, player_ucid)``: one player may sit in several squadrons, and a write to one
    squadron never touches another's row.
    """

    def __init__(self, *, players=(CO, XO, OTHER), squadrons=None, members=None, names=None):
        self.players = set(players)
        self.squadrons = dict(squadrons or {})
        #: player ucid -> {squadron id: rank or None for a plain member}
        self.members: dict[str, dict[int, str | None]] = dict(members or {})
        #: player ucid -> the ``players.name`` the database holds; an absent one is no row at all
        self.names: dict[str, str] = dict(names or {})
        self.statements: list[tuple[str, object]] = []
        self.next_id = max(self.squadrons, default=0) + 1

    def connection(self):
        return _Conn(self)

    def seats(self, player: str) -> dict[int, str | None]:
        """Every squadron *player* holds a seat in, with the rank of each."""
        return self.members.get(player, {})

    def run(self, statement: str, params):
        from psycopg.errors import UniqueViolation

        if statement.startswith("SELECT 1 FROM players"):
            return ([(1,)] if params[0] in self.players else []), -1
        if statement.startswith("SELECT 1 FROM squadron_members"):
            return ([(1,)] if params[0] in self.seats(params[1]) else []), -1
        #: a roster-precheck shaped query still answers from the seats this double holds, so a
        #: cross-squadron refusal re-added to the action would be caught by the pins rather than
        #: silently passing over a double that cannot see it
        if statement.startswith("SELECT s.name FROM squadron_members"):
            player = params[0]
            seats = self.seats(player)
            if "AND m.squadron_id <> %s" in statement:
                others = [owner for owner in seats if owner != params[1]]
            else:
                others = list(seats)
            if not others:
                return [], -1
            return [(self.squadrons[others[0]]["name"],)], -1
        if statement.startswith("SELECT name, co_ucid, xo_ucid FROM squadrons WHERE id"):
            row = self.squadrons.get(params[0])
            if row is None:
                return [], -1
            return [(row["name"], row.get("co_ucid"), row.get("xo_ucid"))], -1
        if statement.startswith("SELECT name FROM squadrons WHERE id"):
            row = self.squadrons.get(params[0])
            if row is None:
                return [], -1
            return [(row["name"],)], -1
        if statement.startswith("SELECT m.player_ucid, m.rank, p.name"):
            squadron = params[0]
            rows = [(player, seats[squadron], self.names.get(player))
                    for player, seats in self.members.items() if squadron in seats]
            # the statement's own order: ``ORDER BY p.name NULLS LAST, m.player_ucid``
            rows.sort(key=lambda row: (row[2] is None, row[2] or "", row[0]))
            return rows, len(rows)
        if statement.startswith("SELECT s.id, s.name"):
            rows = []
            for squadron_id, row in sorted(self.squadrons.items()):
                members = sum(1 for player, seats in self.members.items()
                              if squadron_id in seats)
                rows.append((squadron_id, row.get("name", ""), row.get("description"),
                             row.get("image_url") or "", bool(row.get("locked")),
                             row.get("co_ucid"), row.get("xo_ucid"), row.get("role"),
                             row.get("channel"), row.get("first_joined"), members,
                             self.names.get(row.get("co_ucid")),
                             self.names.get(row.get("xo_ucid"))))
            return rows, len(rows)
        if statement.startswith("INSERT INTO squadrons"):
            name = params[0]
            if any(row["name"] == name for row in self.squadrons.values()):
                raise UniqueViolation("idx_squadrons_name")
            squadron_id = self.next_id
            self.next_id += 1
            self.squadrons[squadron_id] = {
                "name": name, "description": params[1], "role": params[2],
                "channel": params[3], "locked": params[4], "co_ucid": params[5],
                "xo_ucid": None, "image_url": "",
            }
            return [(squadron_id,)], 1
        if statement.startswith("INSERT INTO squadron_members"):
            # the key is (squadron id, player): a seat elsewhere is another row, never a conflict
            squadron, player = params[0], params[1]
            if len(params) == 3:
                rank = params[2]
            else:
                # a literal rank in the statement (``VALUES (%s, %s, 'CO')``) is no parameter
                rank = "CO" if "'CO'" in statement else None
            if "DO NOTHING" in statement and squadron in self.seats(player):
                return [], 0
            self.members.setdefault(player, {})[squadron] = rank
            return ([(player,)] if "RETURNING" in statement else []), 1
        if statement.startswith("DELETE FROM squadrons"):
            row = self.squadrons.pop(params[0], None)
            if row is None:
                return [], 0
            for seats in self.members.values():
                seats.pop(params[0], None)
            return [(row["name"],)], 1
        if statement.startswith("DELETE FROM squadron_members"):
            squadron, player = params
            if self.members.get(player, {}).pop(squadron, None) is None:
                return [], 0
            return [], 1
        if statement.startswith("UPDATE squadrons SET name = %s"):
            label, note, image, role, channel, locked, squadron = params
            row = self.squadrons.get(squadron)
            if row is None:
                return [], 0
            if any(other != squadron and other_row["name"] == label
                   for other, other_row in self.squadrons.items()):
                raise UniqueViolation("idx_squadrons_name")
            row.update({"name": label, "description": note, "image_url": image, "role": role,
                        "channel": channel, "locked": locked})
            return [(label,)], 1
        if statement.startswith("UPDATE squadrons SET") and "= NULL WHERE id = %s" in statement:
            column = "co_ucid" if "SET co_ucid" in statement else "xo_ucid"
            row = self.squadrons.get(params[0])
            if row is None:
                return [], 0
            row[column] = None
            return [], 1
        if statement.startswith("UPDATE squadrons SET"):
            if "locked = %s" in statement:
                state, squadron = params
                row = self.squadrons.get(squadron)
                if row is None:
                    return [], 0
                row["locked"] = state
                return [(row["name"],)], 1
            player, same, squadron = params
            column = "co_ucid" if "SET co_ucid" in statement else "xo_ucid"
            other = "xo_ucid" if column == "co_ucid" else "co_ucid"
            row = self.squadrons.get(squadron)
            row[column] = player
            if row.get(other) == same:
                row[other] = None
            return [], 1
        if statement.startswith("UPDATE squadron_members SET rank = NULL"):
            if "AND player_ucid = %s AND rank = %s" in statement:
                # the empty-post write: the roster row of the ONE holder loses its rank
                squadron, holder, rank = params
                if self.members.get(holder, {}).get(squadron) == rank:
                    self.members[holder][squadron] = None
                    return [], 1
                return [], 0
            # one post, one holder: the seat the rank was taken FROM is cleared, the new holder's
            # own row is left alone
            squadron, keeper, rank = params
            cleared = 0
            for player, seats in self.members.items():
                if player != keeper and seats.get(squadron) == rank:
                    seats[squadron] = None
                    cleared += 1
            return [], cleared
        return [], -1

    def audited_kinds(self) -> list[str]:
        return [statement for statement, _ in self.statements]


class AuditBot:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def audit(self, message, **kwargs):
        self.calls.append((message, kwargs))


@pytest.fixture
def bot_stub():
    """The ``BotService`` the audit seam resolves: one bot with an audit sink."""
    from core.services.registry import ServiceRegistry
    from services.bot.service import BotService

    bot = AuditBot()
    saved = ServiceRegistry._singletons.get(BotService)
    ServiceRegistry._singletons[BotService] = types.SimpleNamespace(bot=bot)
    try:
        yield bot
    finally:
        if saved is None:
            ServiceRegistry._singletons.pop(BotService, None)
        else:
            ServiceRegistry._singletons[BotService] = saved


def context(store, *, transport=TRANSPORT_WEB, roles=("DCS Admin",), manager=False):
    """A real ``ActionContext`` carrying this transport, these roles and the store as its pool.

    ``manager=True`` gives it a RESOLVED, RESTRICTED scope and no role — the console's manager
    identity, which the page's ``scope_grants=False`` capabilities refuse.
    """
    ctx = ActionContext(node=types.SimpleNamespace(apool=store),
                        bus=types.SimpleNamespace(servers={}))
    ctx._transport = transport
    ctx._roles = frozenset(roles)
    if manager:
        ctx._scope = types.SimpleNamespace(resolved=True, unrestricted=False)
    return ctx


# --------------------------------------------------------------------------- the door

@pytest.mark.asyncio
async def test_a_non_console_transport_is_refused_and_writes_nothing(bot_stub):
    store = Store()
    result = await create_squadron(context(store, transport=TRANSPORT_DISCORD), "Jolly Rogers")
    assert result.success is False
    assert result.message == CONSOLE_ONLY
    assert store.statements == []


@pytest.mark.asyncio
async def test_a_caller_without_the_role_is_refused_and_writes_nothing(bot_stub):
    store = Store()
    result = await create_squadron(context(store, roles=("DCS Player",)), "Jolly Rogers")
    assert result.success is False
    assert result.message == CAPABILITY_REFUSAL
    assert store.statements == []
    assert len(bot_stub.calls) == 1


@pytest.mark.asyncio
async def test_the_read_refuses_a_non_console_transport_and_a_caller_without_the_role(bot_stub):
    store = Store()
    wrong_transport = await list_squadrons(context(store, transport=TRANSPORT_DISCORD))
    assert wrong_transport.success is False
    assert wrong_transport.message == CONSOLE_ONLY
    refused = await list_squadrons(context(store, roles=("DCS Player",)))
    assert refused.success is False
    assert refused.message == CAPABILITY_REFUSAL
    assert store.statements == []


@pytest.mark.asyncio
async def test_the_read_returns_every_squadron_with_its_roster_count(bot_stub):
    store = Store(squadrons={2: {"name": "Jolly Rogers", "description": "VFA-103",
                                 "image_url": "https://example.org/vfa103.png",
                                 "locked": True, "co_ucid": CO, "xo_ucid": XO,
                                 "role": 123, "channel": 456, "first_joined": "2026-01-02"},
                             1: {"name": "Cobra", "description": None, "locked": False}},
                  members={CO: {2: "CO"}, XO: {2: "XO"}, OTHER: {2: "Member"}},
                  names={CO: "Maverick", XO: "Viper-1"})
    result = await list_squadrons(context(store))
    assert result.success is True
    rows = result.data["squadrons"]
    assert [row["name"] for row in rows] == ["Cobra", "Jolly Rogers"]
    jolly = rows[1]
    assert jolly == {"id": 2, "name": "Jolly Rogers", "description": "VFA-103",
                     "image_url": "https://example.org/vfa103.png",
                     "locked": True, "co_ucid": CO, "xo_ucid": XO, "role": 123,
                     "channel": 456, "members": 3, "first_joined": "2026-01-02",
                     "co_name": "Maverick", "xo_name": "Viper-1"}
    cobra = rows[0]
    assert cobra["description"] == ""
    assert cobra["image_url"] == ""
    assert cobra["locked"] is False
    assert cobra["members"] == 0
    assert cobra["first_joined"] is None


@pytest.mark.asyncio
async def test_a_commander_with_no_players_row_answers_a_name_of_empty(bot_stub):
    """The post is a UCID first: an unknown player keeps the post and answers no name."""
    store = Store(squadrons={2: {"name": "Jolly Rogers", "co_ucid": CO, "xo_ucid": XO}},
                  members={CO: {2: "CO"}}, names={})
    result = await list_squadrons(context(store))
    assert result.success is True
    row = result.data["squadrons"][0]
    assert (row["co_ucid"], row["xo_ucid"]) == (CO, XO)
    assert (row["co_name"], row["xo_name"]) == ("", "")


@pytest.mark.asyncio
async def test_a_squadron_with_no_commander_answers_both_names_empty(bot_stub):
    """No post at all is still BOTH fields: empty strings, never a missing key."""
    store = Store(squadrons={2: {"name": "Jolly Rogers", "co_ucid": None, "xo_ucid": None}})
    result = await list_squadrons(context(store))
    assert result.success is True
    row = result.data["squadrons"][0]
    assert "co_name" in row and "xo_name" in row
    assert (row["co_name"], row["xo_name"]) == ("", "")


@pytest.mark.asyncio
async def test_the_roster_read_refuses_a_non_console_transport_and_a_caller_without_the_role(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}}, members={CO: {7: "CO"}})
    wrong = await list_squadron_members(context(store, transport=TRANSPORT_DISCORD), 7)
    assert wrong.success is False
    assert wrong.message == CONSOLE_ONLY
    refused = await list_squadron_members(context(store, roles=("DCS Player",)), 7)
    assert refused.success is False
    assert refused.message == CAPABILITY_REFUSAL
    assert store.statements == []


@pytest.mark.asyncio
async def test_the_roster_answers_the_seats_in_name_order_with_the_player_name(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}},
                  members={CO: {7: "CO"}, XO: {7: "XO"}, OTHER: {7: None}},
                  names={CO: "Maverick", XO: "Viper-1", OTHER: "Ghost"})
    result = await list_squadron_members(context(store), 7)
    assert result.success is True
    assert result.data == {"squadron_id": 7, "members": [
        {"ucid": OTHER, "name": "Ghost", "rank": ""},
        {"ucid": CO, "name": "Maverick", "rank": "CO"},
        {"ucid": XO, "name": "Viper-1", "rank": "XO"},
    ]}


@pytest.mark.asyncio
async def test_a_seat_without_a_player_row_keeps_the_seat_and_answers_an_empty_name(bot_stub):
    """A removed player still holds the roster row: the read answers the empty name, not a gap."""
    store = Store(squadrons={7: {"name": "Jolly Rogers"}},
                  members={CO: {7: "CO"}, OTHER: {7: None}}, names={CO: "Maverick"})
    result = await list_squadron_members(context(store), 7)
    assert result.success is True
    assert result.data["members"] == [
        {"ucid": CO, "name": "Maverick", "rank": "CO"},
        {"ucid": OTHER, "name": "", "rank": ""},
    ]


@pytest.mark.asyncio
async def test_the_roster_holds_one_squadrons_seats_only(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}, 8: {"name": "Cobra"}},
                  members={CO: {7: "CO", 8: None}}, names={CO: "Maverick"})
    result = await list_squadron_members(context(store), 7)
    assert result.data["members"] == [{"ucid": CO, "name": "Maverick", "rank": "CO"}]


@pytest.mark.asyncio
async def test_a_roster_read_without_a_pool_is_the_typed_refusal(bot_stub):
    ctx = context(Store())
    ctx.node = types.SimpleNamespace(apool=None)
    result = await list_squadron_members(ctx, 7)
    assert result.success is False
    assert result.message == DB_UNAVAILABLE


@pytest.mark.asyncio
async def test_the_door_refusal_holds_for_every_action(bot_stub):
    store = Store()
    ctx = context(store, roles=())
    for call in (list_squadrons(ctx),
                 list_squadron_members(ctx, 1),
                 create_squadron(ctx, "x"),
                 update_squadron(ctx, 1, "x"),
                 delete_squadron(ctx, 1),
                 add_squadron_member(ctx, 1, CO),
                 remove_squadron_member(ctx, 1, CO),
                 assign_squadron_commander(ctx, 1, CO),
                 clear_squadron_post(ctx, 1),
                 lock_squadron(ctx, 1)):
        result = await call
        assert result.success is False
        assert result.message == CAPABILITY_REFUSAL
    assert store.statements == []


@pytest.mark.asyncio
async def test_a_manager_with_no_role_is_refused_by_every_action(bot_stub):
    """The action's check is the DECLARED roles only — the page's ``scope_grants=False`` rule.

    A manager (a resolved, restricted scope and no role) is refused by both capabilities at the
    route, so the action may not be the wider of the two doors: it refuses the same caller on every
    action, and writes nothing.
    """
    store = Store(squadrons={1: {"name": "Jolly Rogers"}})
    ctx = context(store, roles=(), manager=True)
    assert ctx.manages_only is True, "floor: this context really is a manager"
    for call in (list_squadrons(ctx),
                 list_squadron_members(ctx, 1),
                 create_squadron(ctx, "Cobra"),
                 update_squadron(ctx, 1, "Cobra"),
                 delete_squadron(ctx, 1),
                 add_squadron_member(ctx, 1, CO),
                 remove_squadron_member(ctx, 1, CO),
                 assign_squadron_commander(ctx, 1, CO),
                 clear_squadron_post(ctx, 1),
                 lock_squadron(ctx, 1)):
        result = await call
        assert result.success is False
        assert result.message == CAPABILITY_REFUSAL
    assert store.statements == []


# --------------------------------------------------------------------------- create

@pytest.mark.asyncio
async def test_create_writes_the_row_with_its_names_and_ids(bot_stub):
    store = Store()
    result = await create_squadron(context(store), "  Jolly Rogers  ", description=" VFA-103 ",
                                   role_id="123456789012345678",
                                   channel_id=987654321098765432, locked="on")
    assert result.success is True
    row = store.squadrons[result.data["squadron_id"]]
    assert row["name"] == "Jolly Rogers"
    assert row["description"] == "VFA-103"
    assert row["role"] == 123456789012345678
    assert row["channel"] == 987654321098765432
    assert row["locked"] is True
    assert row["co_ucid"] is None


@pytest.mark.asyncio
async def test_create_with_a_commander_puts_them_on_the_roster_as_co(bot_stub):
    store = Store()
    result = await create_squadron(context(store), "Jolly Rogers", co_ucid=CO)
    assert result.success is True
    squadron_id = result.data["squadron_id"]
    assert store.seats(CO) == {squadron_id: "CO"}
    assert store.squadrons[squadron_id]["co_ucid"] == CO
    assert result.data["co_ucid"] == CO


@pytest.mark.asyncio
async def test_a_duplicate_name_is_refused_and_nothing_is_kept(bot_stub):
    store = Store(squadrons={1: {"name": "Jolly Rogers"}})
    result = await create_squadron(context(store), "Jolly Rogers")
    assert result.success is False
    assert result.message == DUPLICATE_NAME.format(name="Jolly Rogers")
    assert list(store.squadrons) == [1]


@pytest.mark.asyncio
async def test_a_commander_of_another_squadron_keeps_that_seat_and_takes_the_new_one(bot_stub):
    """A player MAY be in several squadrons: creating a second one makes a second seat.

    The rolled-back one-squadron rule would refuse this caller and leave the roster untouched; the
    table's key is ``(squadron_id, player_ucid)``, so both rows exist afterwards and the first
    squadron is not disturbed.
    """
    store = Store(squadrons={1: {"name": "Jolly Rogers"}}, members={CO: {1: "CO"}})
    result = await create_squadron(context(store), "Cobra", co_ucid=CO)
    assert result.success is True
    squadron_id = result.data["squadron_id"]
    assert store.seats(CO) == {1: "CO", squadron_id: "CO"}, \
        "the commander lost a seat, or did not gain the new one"
    assert store.squadrons[1].get("co_ucid") is None, "the first squadron was touched"
    assert store.squadrons[squadron_id]["co_ucid"] == CO


@pytest.mark.asyncio
async def test_an_unknown_commander_and_a_long_name_write_nothing(bot_stub):
    store = Store(players=())
    unknown = await create_squadron(context(store), "Cobra", co_ucid=CO)
    assert unknown.success is False
    assert unknown.message == UNKNOWN_PLAYER.format(ucid=CO)

    long = await create_squadron(context(store), "x" * 65)
    assert long.success is False
    assert long.message == NAME_REFUSAL.format(maximum=64)

    empty = await create_squadron(context(store), "   ")
    assert empty.success is False
    assert "INSERT INTO squadrons" not in " ".join(store.audited_kinds())


@pytest.mark.asyncio
async def test_a_malformed_ucid_is_refused_before_the_database(bot_stub):
    store = Store()
    result = await create_squadron(context(store), "Cobra", co_ucid="not-a-ucid")
    assert result.success is False
    assert result.message == UCID_REFUSAL
    assert not any("INSERT" in statement for statement in store.audited_kinds())


# --------------------------------------------------------------------------- assign

@pytest.mark.asyncio
async def test_assigning_a_co_moves_the_roster_row_and_the_column(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": None, "xo_ucid": None}},
                  members={CO: {7: None}})
    result = await assign_squadron_commander(context(store), 7, CO, rank="co")
    assert result.success is True
    assert {key: result.data[key] for key in ("squadron_id", "ucid", "rank")} == \
        {"squadron_id": 7, "ucid": CO, "rank": "CO"}
    assert store.seats(CO) == {7: "CO"}
    assert store.squadrons[7]["co_ucid"] == CO


@pytest.mark.asyncio
async def test_handing_the_co_post_to_another_member_clears_the_previous_holder(bot_stub):
    """A squadron has ONE CO: the player who held the post leaves it, on the roster as well as on
    ``squadrons``. The roster row is what the page tags and what the Discord notification reads, so a
    seat left behind shows two COs and messages the wrong pilot."""
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": CO, "xo_ucid": None}},
                  members={CO: {7: "CO"}, XO: {7: None}})
    result = await assign_squadron_commander(context(store), 7, XO, rank="CO")
    assert result.success is True
    assert store.squadrons[7]["co_ucid"] == XO
    assert store.seats(XO) == {7: "CO"}
    assert store.seats(CO) == {7: None}, "the previous CO kept the post on their roster row"

    roster = await list_squadron_members(context(store), 7)
    holders = [member["ucid"] for member in roster.data["members"] if member["rank"] == "CO"]
    assert holders == [XO], f"the roster shows more than one CO: {holders}"


@pytest.mark.asyncio
async def test_handing_the_xo_post_to_another_member_clears_the_previous_holder(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": CO, "xo_ucid": XO}},
                  members={CO: {7: "CO"}, XO: {7: "XO"}, OTHER: {7: None}})
    result = await assign_squadron_commander(context(store), 7, OTHER, rank="XO")
    assert result.success is True
    assert store.squadrons[7]["xo_ucid"] == OTHER
    assert store.seats(XO) == {7: None}, "the previous XO kept the post on their roster row"
    assert store.seats(CO) == {7: "CO"}, "the CO's own post was disturbed"


@pytest.mark.asyncio
async def test_promoting_the_xo_to_co_clears_the_xo_post(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": CO, "xo_ucid": XO}},
                  members={XO: {7: "XO"}})
    result = await assign_squadron_commander(context(store), 7, XO, rank="XO")
    assert result.success is True
    assert store.squadrons[7]["xo_ucid"] == XO
    result = await assign_squadron_commander(context(store), 7, XO, rank="CO")
    assert result.success is True
    assert store.squadrons[7]["co_ucid"] == XO
    assert store.squadrons[7]["xo_ucid"] is None
    assert store.seats(XO) == {7: "CO"}


@pytest.mark.asyncio
async def test_an_unknown_rank_or_squadron_is_refused(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}})
    rank = await assign_squadron_commander(context(store), 7, CO, rank="captain")
    assert rank.success is False
    assert rank.message == RANK_REFUSAL

    missing = await assign_squadron_commander(context(store), 99, CO)
    assert missing.success is False
    assert missing.message == UNKNOWN_SQUADRON.format(squadron_id=99)
    assert store.members == {}


@pytest.mark.asyncio
async def test_a_player_in_another_squadron_gains_this_seat_as_well(bot_stub):
    """The one-squadron rule was rolled back, so the seat is ADDED, never moved.

    A refusal here would be the rolled-back index speaking: both rows must exist after the call, and
    the squadron the player already commanded must still name them.
    """
    store = Store(squadrons={7: {"name": "Jolly Rogers"}, 8: {"name": "Cobra", "co_ucid": CO}},
                  members={CO: {8: "CO", 7: None}})
    result = await assign_squadron_commander(context(store), 7, CO)
    assert result.success is True
    assert store.seats(CO) == {8: "CO", 7: "CO"}, "the commander lost a seat, or gained none"
    assert store.squadrons[8]["co_ucid"] == CO, "the other squadron's command was touched"
    assert store.squadrons[7]["co_ucid"] == CO


# --------------------------------------------------------------------------- clear

@pytest.mark.asyncio
async def test_clearing_the_co_post_empties_the_column_and_the_roster_rank(bot_stub):
    """Both places the rank is read from go empty: the column AND the holder's roster row."""
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": CO, "xo_ucid": XO}},
                  members={CO: {7: "CO"}, XO: {7: "XO"}})
    result = await clear_squadron_post(context(store), 7, rank="co")
    assert result.success is True
    assert {key: result.data[key] for key in ("squadron_id", "rank", "cleared")} == \
        {"squadron_id": 7, "rank": "CO", "cleared": True}
    assert store.squadrons[7]["co_ucid"] is None
    assert store.seats(CO) == {7: None}, "the holder kept the post on their roster row"
    assert store.squadrons[7]["xo_ucid"] == XO, "the other post was touched"
    assert store.seats(XO) == {7: "XO"}, "the other post's holder lost their rank"

    roster = await list_squadron_members(context(store), 7)
    tags = [member["ucid"] for member in roster.data["members"] if member["rank"] == "CO"]
    assert tags == [], f"the roster still tags a CO: {tags}"
    assert any("CO" in message and "Jolly Rogers" in message
               for message, _kwargs in bot_stub.calls), "the audit does not name the cleared post"


@pytest.mark.asyncio
async def test_clearing_the_xo_post_leaves_the_co_alone(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": CO, "xo_ucid": XO}},
                  members={CO: {7: "CO"}, XO: {7: "XO"}})
    result = await clear_squadron_post(context(store), 7, rank="XO")
    assert result.success is True
    assert store.squadrons[7]["xo_ucid"] is None
    assert store.seats(XO) == {7: None}
    assert store.squadrons[7]["co_ucid"] == CO
    assert store.seats(CO) == {7: "CO"}


@pytest.mark.asyncio
async def test_an_assigned_co_survives_the_form_emptying_the_post(bot_stub):
    """Assign a CO, then empty the post: the column AND the roster tag go, not just one."""
    store = Store(squadrons={7: {"name": "Jolly Rogers"}}, members={CO: {7: None}})
    assigned = await assign_squadron_commander(context(store), 7, CO)
    assert assigned.success is True and store.squadrons[7]["co_ucid"] == CO
    roster = await list_squadron_members(context(store), 7)
    assert [member["rank"] for member in roster.data["members"]] == ["CO"], "floor: no CO was set"

    result = await clear_squadron_post(context(store), 7, rank="CO")
    assert result.success is True
    assert store.squadrons[7]["co_ucid"] is None
    assert store.seats(CO) == {7: None}
    roster = await list_squadron_members(context(store), 7)
    assert [member["rank"] for member in roster.data["members"]] == [""], \
        "the roster still shows a CO tag"


@pytest.mark.asyncio
async def test_clearing_an_empty_post_is_a_success_that_writes_nothing(bot_stub):
    """The caller asked for an empty post and it already is one: no error, no statement."""
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": None, "xo_ucid": XO}},
                  members={XO: {7: "XO"}})
    result = await clear_squadron_post(context(store), 7, rank="CO")
    assert result.success is True
    assert result.data["cleared"] is False
    assert result.message == POST_EMPTY.format(rank="CO", name="Jolly Rogers")
    assert not any(statement.startswith("UPDATE squadrons") for statement in store.audited_kinds())
    assert not any(statement.startswith("UPDATE squadron_members")
                   for statement in store.audited_kinds())
    assert len(bot_stub.calls) == 1, "a no-op clear left no audit entry"


@pytest.mark.asyncio
async def test_an_unknown_rank_is_refused_before_any_statement(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": CO}},
                  members={CO: {7: "CO"}})
    result = await clear_squadron_post(context(store), 7, rank="captain")
    assert result.success is False
    assert result.message == RANK_REFUSAL
    assert store.statements == [], "a refused rank reached the database"
    assert store.squadrons[7]["co_ucid"] == CO


@pytest.mark.asyncio
async def test_clearing_an_unknown_squadron_is_refused(bot_stub):
    store = Store()
    result = await clear_squadron_post(context(store), 99)
    assert result.success is False
    assert result.message == UNKNOWN_SQUADRON.format(squadron_id=99)
    assert not any(statement.startswith("UPDATE") for statement in store.audited_kinds())


# --------------------------------------------------------------------------- lock

@pytest.mark.asyncio
async def test_lock_round_trips_and_refuses_an_unknown_squadron(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "locked": False}})
    closed = await lock_squadron(context(store), 7)
    assert closed.success is True
    assert {key: closed.data[key] for key in ("squadron_id", "locked")} == \
        {"squadron_id": 7, "locked": True}
    assert store.squadrons[7]["locked"] is True

    opened = await lock_squadron(context(store), 7, locked=False)
    assert opened.success is True
    assert store.squadrons[7]["locked"] is False

    missing = await lock_squadron(context(store), 99)
    assert missing.success is False
    assert missing.message == UNKNOWN_SQUADRON.format(squadron_id=99)


# --------------------------------------------------------------------------- the audit

@pytest.mark.asyncio
async def test_every_write_and_every_refusal_records_one_audit_entry(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "locked": False}})
    await create_squadron(context(store), "Cobra")
    await lock_squadron(context(store), 7)
    await create_squadron(context(store, roles=()), "Refused")
    assert len(bot_stub.calls) == 3
    assert all(call[0] for call in bot_stub.calls)


@pytest.mark.asyncio
async def test_the_create_audit_names_the_co_it_named(bot_stub):
    """A commander assigned by CREATE leaves a trail that names WHICH pilot took the post."""
    store = Store()
    await create_squadron(context(store), "Jolly Rogers", co_ucid=CO)
    assert len(bot_stub.calls) == 1
    message = bot_stub.calls[0][0]
    assert "Jolly Rogers" in message and CO in message, message


@pytest.mark.asyncio
async def test_a_create_without_a_co_audits_the_name_alone(bot_stub):
    store = Store()
    await create_squadron(context(store), "Cobra")
    message = bot_stub.calls[0][0]
    assert "Cobra" in message
    assert CO not in message


# --------------------------------------------------------------------------- the roster rule

@pytest.mark.asyncio
async def test_a_non_member_cannot_be_made_co(bot_stub):
    """A command post is always a seat: the promotion never creates the roster row."""
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": None}},
                  members={OTHER: {7: None}})
    result = await assign_squadron_commander(context(store), 7, CO)
    assert result.success is False
    assert result.message == NOT_A_MEMBER
    assert store.seats(CO) == {}, "the refusal created the seat it refused"
    assert store.squadrons[7]["co_ucid"] is None


@pytest.mark.asyncio
async def test_a_member_can_be_made_co(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": None}},
                  members={CO: {7: None}})
    result = await assign_squadron_commander(context(store), 7, CO)
    assert result.success is True
    assert store.seats(CO) == {7: "CO"}
    assert store.squadrons[7]["co_ucid"] == CO


@pytest.mark.asyncio
async def test_membership_of_another_squadron_is_not_membership_of_this_one(bot_stub):
    """The rule is per squadron: a CO elsewhere is a stranger here."""
    store = Store(squadrons={7: {"name": "Jolly Rogers"}, 8: {"name": "Cobra"}},
                  members={CO: {8: "CO"}})
    result = await assign_squadron_commander(context(store), 7, CO)
    assert result.success is False
    assert result.message == NOT_A_MEMBER
    assert store.seats(CO) == {8: "CO"}


# --------------------------------------------------------------------------- the roster writes

@pytest.mark.asyncio
async def test_adding_a_member_writes_a_seat_with_no_command_rank(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}})
    result = await add_squadron_member(context(store), 7, CO.upper())
    assert result.success is True
    assert result.data["added"] is True
    assert {key: result.data[key] for key in ("squadron_id", "ucid")} == \
        {"squadron_id": 7, "ucid": CO}
    assert store.seats(CO) == {7: None}


@pytest.mark.asyncio
async def test_a_duplicate_add_is_a_success_and_writes_nothing(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}}, members={CO: {7: None}})
    result = await add_squadron_member(context(store), 7, CO)
    assert result.success is True
    assert result.message == ALREADY_MEMBER.format(ucid=CO, name="Jolly Rogers")
    assert result.data["added"] is False
    assert store.seats(CO) == {7: None}


@pytest.mark.asyncio
async def test_an_unknown_player_and_an_unknown_squadron_are_refused(bot_stub):
    store = Store(players=(), squadrons={7: {"name": "Jolly Rogers"}})
    unknown = await add_squadron_member(context(store), 7, CO)
    assert unknown.success is False
    assert unknown.message == UNKNOWN_PLAYER.format(ucid=CO)
    assert store.members == {}

    missing = await add_squadron_member(context(Store()), 99, CO)
    assert missing.success is False
    assert missing.message == UNKNOWN_SQUADRON.format(squadron_id=99)


@pytest.mark.asyncio
async def test_removing_a_member_deletes_the_seat_and_leaves_co_xo_to_the_trigger(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "co_ucid": CO}},
                  members={CO: {7: "CO"}})
    result = await remove_squadron_member(context(store), 7, CO)
    assert result.success is True
    assert result.data["removed"] is True
    assert store.seats(CO) == {}
    # trg_clear_co_xo clears co_ucid/xo_ucid after the delete: a second UPDATE here would be a
    # write for a fact the trigger already owns
    assert not any(statement.startswith("UPDATE squadrons") for statement in store.audited_kinds())


@pytest.mark.asyncio
async def test_removing_a_player_who_is_not_on_the_roster_is_a_success(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}}, members={OTHER: {7: None}})
    result = await remove_squadron_member(context(store), 7, CO)
    assert result.success is True
    assert result.message == NOT_ON_ROSTER.format(ucid=CO, name="Jolly Rogers")
    assert result.data["removed"] is False


# --------------------------------------------------------------------------- update

@pytest.mark.asyncio
async def test_update_writes_the_label_note_image_and_references(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}})
    result = await update_squadron(context(store), 7, "  Cobra  ", description=" VFA-103 ",
                                   image_url=" https://example.org/cobra.png ",
                                   role_id="123456789012345678",
                                   channel_id="987654321098765432", locked="on")
    assert result.success is True
    row = store.squadrons[7]
    assert (row["name"], row["description"], row["image_url"], row["role"], row["channel"],
            row["locked"]) == ("Cobra", "VFA-103", "https://example.org/cobra.png",
                               123456789012345678, 987654321098765432, True)
    assert {key: result.data[key] for key in ("squadron_id", "name", "image_url")} == \
        {"squadron_id": 7, "name": "Cobra", "image_url": "https://example.org/cobra.png"}


@pytest.mark.asyncio
async def test_an_empty_image_is_allowed_and_clears_the_column(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers",
                                 "image_url": "https://example.org/a.png"}})
    result = await update_squadron(context(store), 7, "Jolly Rogers", image_url="  ")
    assert result.success is True
    assert store.squadrons[7]["image_url"] == ""


@pytest.mark.parametrize("image", ["javascript:alert(1)", "data:text/html,x", "squadrons/x.png",
                                   "/x.png", "//example.org/x.png", "ftp://example.org/x.png"])
@pytest.mark.asyncio
async def test_a_bad_image_is_refused_and_names_the_field(bot_stub, image):
    store = Store(squadrons={7: {"name": "Jolly Rogers",
                                 "image_url": "https://example.org/a.png"}})
    result = await update_squadron(context(store), 7, "Jolly Rogers", image_url=image)
    assert result.success is False
    assert result.message == IMAGE_REFUSAL
    assert "image" in result.message.lower()
    assert store.squadrons[7]["image_url"] == "https://example.org/a.png", \
        "a refused image reached the row"


@pytest.mark.asyncio
async def test_an_empty_name_is_refused_and_writes_nothing(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}})
    result = await update_squadron(context(store), 7, "   ")
    assert result.success is False
    assert result.message == NAME_REFUSAL.format(maximum=64)
    assert store.squadrons[7]["name"] == "Jolly Rogers"


@pytest.mark.asyncio
async def test_a_name_another_squadron_holds_is_refused(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers", "description": "VFA-103"},
                             8: {"name": "Cobra"}})
    result = await update_squadron(context(store), 7, "Cobra", description="x")
    assert result.success is False
    assert result.message == DUPLICATE_NAME.format(name="Cobra")
    assert (store.squadrons[7]["name"], store.squadrons[7]["description"]) == \
        ("Jolly Rogers", "VFA-103"), "a refused rename touched the row"


# --------------------------------------------------------------------------- delete

@pytest.mark.asyncio
async def test_a_delete_removes_the_squadron_and_its_roster(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}}, members={CO: {7: "CO"}})
    result = await delete_squadron(context(store), 7)
    assert result.success is True
    assert {key: result.data[key] for key in ("squadron_id", "name")} == \
        {"squadron_id": 7, "name": "Jolly Rogers"}
    assert store.squadrons == {}
    assert store.seats(CO) == {}
    assert any("Jolly Rogers" in message for message, _kwargs in bot_stub.calls), \
        "the deletion audit does not name the squadron"
    assert not any(statement.startswith("DELETE FROM squadron_members")
                   for statement in store.audited_kinds()), \
        "the roster is removed by the schema's cascade, not by a statement here"


@pytest.mark.asyncio
async def test_a_delete_of_an_unknown_squadron_is_refused(bot_stub):
    store = Store(squadrons={7: {"name": "Jolly Rogers"}})
    result = await delete_squadron(context(store), 99)
    assert result.success is False
    assert result.message == UNKNOWN_SQUADRON.format(squadron_id=99)
    assert list(store.squadrons) == [7]


# --------------------------------------------------------------------------- discovery

def test_the_console_discovers_every_action_by_import():
    """The real registration path: ``discover_actions`` imports the plugin's module."""
    from core.actions import action_registry, discover_actions, kind_of

    discover_actions(["userstats"])
    registry = action_registry()
    assert kind_of("list_squadrons") == "read"
    assert kind_of("list_squadron_members") == "read"
    for name in ("create_squadron", "update_squadron", "delete_squadron",
                 "add_squadron_member", "remove_squadron_member",
                 "assign_squadron_commander", "clear_squadron_post", "lock_squadron"):
        assert name in registry, name
        assert kind_of(name) == "write"


# --------------------------------------------------------------------------- the schema

def test_a_fresh_install_declares_the_composite_key_and_no_one_squadron_index():
    """``tables.sql`` is a new database's whole schema: one seat per squadron, many squadrons a pilot.

    ``PRIMARY KEY (squadron_id, player_ucid)`` is the only uniqueness the roster needs. A unique
    index on ``player_ucid`` alone refuses a pilot's second squadron on a fresh install, while an
    upgraded database accepts it — the two paths must not disagree.
    """
    sql = USERSTATS_TABLES.read_text(encoding="utf-8")
    assert re.search(r"idx_squadron_members(?!_)", sql) is None, \
        "a fresh install would recreate the one-squadron-per-player index"
    # the plain lookup index an upgraded database keeps from the logbook migration: same name, same column
    lookup = re.search(r"CREATE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_squadron_members_player\s+ON\s+"
                       r"squadron_members\s*\(\s*player_ucid\s*\)\s*;", sql, re.I)
    assert lookup, "a fresh install declares no index on squadron_members(player_ucid)"
    # the same rule under another name is the same defect: one unique index on the player column
    single = re.search(r"CREATE\s+UNIQUE\s+INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?\S+\s+ON\s+"
                       r"squadron_members\s*\(\s*player_ucid\s*\)", sql, re.I)
    assert single is None, f"a unique index on squadron_members(player_ucid) is back: {single.group(0)}"

    block = re.search(r"CREATE TABLE IF NOT EXISTS squadron_members\s*\((.*?)\);", sql, re.S)
    assert block, "the squadron_members table is not in tables.sql"
    assert "PRIMARY KEY (squadron_id, player_ucid)" in block.group(1)


def test_the_image_column_is_not_null_on_both_paths():
    """A fresh install and an upgraded database agree: ``image_url`` is text, never NULL."""
    sql = USERSTATS_TABLES.read_text(encoding="utf-8")
    block = re.search(r"CREATE TABLE IF NOT EXISTS squadrons\s*\((.*?)\);", sql, re.S)
    assert block, "the squadrons table is not in tables.sql"
    assert re.search(r"image_url\s+TEXT\s+NOT\s+NULL\s+DEFAULT\s+''", block.group(1)), \
        "a fresh install declares a nullable image_url"

    update = " ".join((REPO / "plugins" / "userstats" / "db" / "update_v3.16.sql")
                      .read_text(encoding="utf-8").split())
    assert "ADD COLUMN IF NOT EXISTS image_url TEXT NOT NULL DEFAULT ''" in update
    # ADD COLUMN IF NOT EXISTS is a no-op on a database that already carries the column, so the
    # upgrade must normalise the existing rows and the column's own constraints too
    assert "UPDATE squadrons SET image_url = '' WHERE image_url IS NULL" in update
    assert "ALTER COLUMN image_url SET NOT NULL" in update
    assert "ALTER COLUMN image_url SET DEFAULT ''" in update

    version = (REPO / "plugins" / "userstats" / "version.py").read_text(encoding="utf-8")
    # the version is the revision ABOVE the newest update file, so the loader starts at 3.17 and
    # runs update_v3.16.sql — the file that carries this column, and the only one it needs
    assert '"3.17"' in version
