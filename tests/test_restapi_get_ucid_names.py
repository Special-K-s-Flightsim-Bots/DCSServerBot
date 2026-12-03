"""Nickname resolution must answer for a name a player no longer uses.

``players`` carries one row per ucid holding the current name; ``players_hist`` carries each former
name, in force until its ``time``. ``RestAPI.get_ucid`` is the lookup behind every per-nick REST
route, so a nick that only lives in the history used to answer 404 while the bot had it recorded.

The stub cursor applies the statement's own predicates and ordering (name, table, date by the
second, newest occurrence with ``players`` winning a tie) so the rows the endpoints must ignore are
really removed from the answer.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime

import pytest
from fastapi import HTTPException

from plugins.restapi.commands import RestAPI

UCID_PLAYER = "aabbccddeeffgghhiiffkk1234567890"
UCID_HISTORY = "11223344556677889900aabbccddeeff"
HIST_NICK = "Grumpy Historic Nick"

T0 = datetime(2025, 3, 1, 20, 15, 8)
T1 = datetime(2026, 1, 12, 19, 0, 42)
T2 = datetime(2026, 11, 23, 14, 15, 8)


class Cursor:
    """Stands in for the psycopg cursor: records SQL, answers the canned candidates."""

    def __init__(self, owner):
        self.owner = owner
        self.sql = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        self.sql = " ".join(sql.split())
        self.params = params or {}
        self.owner.executed.append((self.sql, self.params))

    def _rows(self):
        rows = list(self.owner.rows)
        if not re.search(r"FROM players\b", self.sql):
            rows = [row for row in rows if row["table"] != "players"]
        if not re.search(r"FROM players_hist\b", self.sql):
            rows = [row for row in rows if row["table"] != "players_hist"]
        rows = [row for row in rows if row["name"] == self.params.get("nick")]
        if "DATE_TRUNC" in self.sql:
            stamp = self.params.get("date")
            rows = [row for row in rows
                    if row["seen"] is not None and row["seen"].replace(microsecond=0)
                    == stamp.replace(microsecond=0)]
        # ORDER BY seen DESC NULLS LAST, origin
        rows.sort(key=lambda row: (row["seen"] is not None,
                                   row["seen"] or datetime.min,
                                   -row["origin"]), reverse=True)
        return rows

    async def fetchone(self):
        rows = self._rows()
        return {"ucid": rows[0]["ucid"]} if rows else None

    async def fetchall(self):
        return [{"ucid": row["ucid"]} for row in self._rows()]


class Connection:
    def __init__(self, owner):
        self.owner = owner

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def cursor(self, **kwargs):
        return Cursor(self.owner)


class Pool:
    def __init__(self, rows):
        self.rows = rows
        self.executed = []

    def connection(self):
        return Connection(self)


def build(rows):
    api = object.__new__(RestAPI)
    api.apool = Pool(rows)
    api.log = logging.getLogger("test.restapi.get_ucid")
    return api


def player(ucid=UCID_PLAYER, name="Special K", seen=T2):
    return {"table": "players", "ucid": ucid, "name": name, "seen": seen, "origin": 0}


def historic(ucid=UCID_HISTORY, name=HIST_NICK, seen=T1):
    return {"table": "players_hist", "ucid": ucid, "name": name, "seen": seen, "origin": 1}


@pytest.mark.asyncio
async def test_a_current_nick_still_resolves():
    """Control: the behaviour that exists today must survive."""
    api = build([player()])
    assert await api.get_ucid("Special K") == UCID_PLAYER


@pytest.mark.asyncio
async def test_a_nick_only_in_the_history_resolves():
    """A pilot renamed away from this nick is still that ucid."""
    api = build([player(), historic()])
    assert await api.get_ucid(HIST_NICK) == UCID_HISTORY
    sql, _ = api.apool.executed[0]
    assert "FROM players_hist" in sql, sql


@pytest.mark.asyncio
async def test_a_historic_nick_resolves_at_its_own_time():
    """A date that names the session the nick was in force resolves; another date does not."""
    api = build([historic()])
    assert await api.get_ucid(HIST_NICK, date=T1.isoformat()) == UCID_HISTORY

    sql, params = api.apool.executed[0]
    assert "DATE_TRUNC('second', time) = DATE_TRUNC('second', %(date)s)" in sql, sql
    assert "DATE_TRUNC('second', last_seen) = DATE_TRUNC('second', %(date)s)" in sql, sql
    assert params["date"] == T1, params


@pytest.mark.asyncio
async def test_a_historic_nick_does_not_resolve_at_an_unrelated_date():
    api = build([historic()])
    with pytest.raises(HTTPException) as raised:
        await api.get_ucid(HIST_NICK, date=T0.isoformat())
    assert raised.value.status_code == 404, raised.value


@pytest.mark.asyncio
async def test_an_unknown_nick_raises_the_existing_404():
    api = build([player(), historic()])
    with pytest.raises(HTTPException) as raised:
        await api.get_ucid("Nobody At All")
    assert raised.value.status_code == 404, raised.value
    assert raised.value.detail == "Player Nobody At All not found", raised.value.detail


@pytest.mark.asyncio
async def test_two_carriers_of_one_nick_answer_the_newer_one():
    """No date: the newest occurrence wins, and players wins a tie."""
    older = historic(ucid=UCID_HISTORY, name="Shared Nick", seen=T0)
    newer = player(ucid=UCID_PLAYER, name="Shared Nick", seen=T2)
    assert await build([older, newer]).get_ucid("Shared Nick") == UCID_PLAYER
    assert await build([newer, older]).get_ucid("Shared Nick") == UCID_PLAYER

    tied_player = player(ucid=UCID_PLAYER, name="Shared Nick", seen=T1)
    assert await build([historic(ucid=UCID_HISTORY, name="Shared Nick", seen=T1),
                        tied_player]).get_ucid("Shared Nick") == UCID_PLAYER


@pytest.mark.asyncio
async def test_the_nick_is_a_bind_and_never_part_of_the_statement():
    nick = "Robert'); DROP TABLE players; --"
    api = build([player(name=nick)])
    assert await api.get_ucid(nick) == UCID_PLAYER
    sql, params = api.apool.executed[0]
    assert nick not in sql, sql
    assert "%(nick)s" in sql, sql
    assert params == {"nick": nick, "date": None}, params
