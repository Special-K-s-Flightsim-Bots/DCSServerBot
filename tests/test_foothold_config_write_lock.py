"""``config_write_lock``: a contended advisory lock on a non-master node fails fast.

The cluster pool carries ``database.lock_timeout``, so ``pg_advisory_xact_lock`` no longer waits
indefinitely for another process. The tests simulate the server-side timeout by raising
``LockNotAvailable`` from the lock statement instead of waiting.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
import pytest

from conftest import asgi_client
from plugins.foothold import missions
from plugins.foothold import webui as foothold_page
from test_webui_foothold import Seam, _app, _cluster, _mission
from test_webui_write_pause import config_dir, sign_in, token_of  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCK_STATEMENT = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"
SAVES_PATH = "/srv/Missions/Saves/Foothold Config.lua"


class FakeConnection:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.statements: list[tuple[str, tuple]] = []
        self.transactions = 0
        self.finished = False

    async def execute(self, statement: str, params: tuple = ()):
        self.statements.append((statement, params))
        if self.error is not None:
            raise self.error

    @asynccontextmanager
    async def transaction(self):
        self.transactions += 1
        try:
            yield self
        finally:
            self.finished = True


class FakePool:
    def __init__(self, conn: FakeConnection):
        self.conn = conn
        self.opens = 0

    @asynccontextmanager
    async def connection(self):
        self.opens += 1
        yield self.conn


class FakeNode:
    def __init__(self, pool: FakePool, *, master: bool):
        self.name = "dcs-02"
        self.master = master
        self.cpool = pool


@pytest.mark.asyncio
async def test_a_contended_lock_on_a_non_master_node_raises_lock_not_available(caplog):
    """The advisory lock wait is bounded by database.lock_timeout, not indefinite."""
    timeout = psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
    conn = FakeConnection(error=timeout)
    pool = FakePool(conn)
    node = FakeNode(pool, master=False)
    entered = False

    with caplog.at_level(logging.WARNING, logger="plugins.foothold.missions"):
        with pytest.raises(psycopg.errors.LockNotAvailable):
            async with missions.config_write_lock(node, SAVES_PATH):
                entered = True

    assert not entered, "the body must not run without the advisory lock"
    assert pool.opens == 1
    assert conn.transactions == 1
    assert conn.finished
    assert conn.statements == [(LOCK_STATEMENT,
                                ("foothold-config:dcs-02:/srv/missions/saves/foothold config.lua",))]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("database.lock_timeout" in r.getMessage() and SAVES_PATH in r.getMessage()
               for r in warnings), [r.getMessage() for r in warnings]


@pytest.mark.asyncio
async def test_a_non_master_node_holds_the_cluster_advisory_lock_for_the_body():
    conn = FakeConnection()
    node = FakeNode(FakePool(conn), master=False)
    ran = False

    async with missions.config_write_lock(node, SAVES_PATH):
        ran = True
        assert conn.statements == [(LOCK_STATEMENT,
                                    ("foothold-config:dcs-02:/srv/missions/saves/foothold config.lua",))]

    assert ran
    assert conn.transactions == 1
    assert conn.finished


@pytest.mark.asyncio
async def test_the_master_node_takes_no_cluster_lock():
    pool = FakePool(FakeConnection())
    node = FakeNode(pool, master=True)

    async with missions.config_write_lock(node, SAVES_PATH):
        pass

    assert pool.opens == 0


def test_config_write_lock_documents_the_pool_lock_timeout():
    doc = missions.config_write_lock.__doc__ or ""
    assert "database.lock_timeout" in doc
    assert "LockNotAvailable" in doc


def test_the_readme_names_the_lock_timeout_on_a_contended_save():
    readme = (REPO_ROOT / "plugins" / "foothold" / "README.md").read_text(encoding="utf-8")
    assert "database.lock_timeout" in readme


def _contended(*args, **kwargs):
    raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")


async def _open_editor(http, server):
    page = await http.get(foothold_page.EDITOR_PATH
                          + f"?server={server.name}&mission=Foothold Afghanistan v6.7.2.miz")
    return token_of(page.text)


@pytest.mark.asyncio
async def test_a_contended_save_answers_the_retry_message_instead_of_a_500(config_dir, monkeypatch):
    """The web editor answers the lock timeout with the retry sentence, not an unhandled 500."""
    seam = Seam().install(monkeypatch)
    server, other = _cluster()
    seam.missions_by_server[server.name] = [_mission()]
    monkeypatch.setattr(foothold_page.missions, "write_target", _contended)
    app = _app(config_dir, [server, other])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        token = await _open_editor(http, server)
        reply = await http.post(
            foothold_page.SAVE_PATH, headers={"accept": "application/json"},
            data={"_csrf_token": token, "config_revision": seam.revision,
                  "server": server.name, "mission": "Foothold Afghanistan v6.7.2.miz",
                  "f.Era": '"Coldwar"'})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["ok"] is False
    assert "Another process is writing this Config" in body["message"]
    assert "database.lock_timeout" in body["message"]


@pytest.mark.asyncio
async def test_a_contended_review_answers_the_retry_message_instead_of_a_500(config_dir, monkeypatch):
    """A lock timeout while marking additions reviewed answers the same sentence through JSON."""
    seam = Seam().install(monkeypatch)
    server, other = _cluster()
    seam.missions_by_server[server.name] = [_mission()]
    monkeypatch.setattr(foothold_page.missions, "mark_reviewed", _contended)
    app = _app(config_dir, [server, other])
    async with asgi_client(app) as http:
        await sign_in(http, "hoster")
        token = await _open_editor(http, server)
        reply = await http.post(
            foothold_page.SAVE_PATH,
            data={"_csrf_token": token, "config_revision": seam.revision,
                  "server": server.name, "mission": "Foothold Afghanistan v6.7.2.miz",
                  "review_additions": "1", "review_key": ["Era"]})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["ok"] is False
    assert "Another process is writing this Config" in body["message"]
    assert "database.lock_timeout" in body["message"]
