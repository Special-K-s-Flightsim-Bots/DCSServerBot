"""The anticheat reads honour the caller's per-server scope (``managed_by``).

Two layers are pinned: the ACTIONS apply the scope through the one helper (``_scoped`` over
``services.webservice.scope.server_in_scope``), and the console PAGE driven by the real actions
over the real scoped request source shows only the caller's servers and refuses a foreign finding,
clip, screenshot, incident or decision with the same 404 as a nonexistent id.
"""
from __future__ import annotations

import types

import pytest

from core import actions as actions_module
from core.action_results import NOT_FOUND
from plugins.anticheat import actions as anticheat_actions
from plugins.anticheat import webui as anticheat_page
from plugins.anticheat.actions import (
    anticheat_decide, anticheat_finding, anticheat_incident, anticheat_incidents,
    anticheat_queue, anticheat_screenshot, anticheat_servers,
)
from services.webservice import db_pool
from services.webservice.scope import Scope
from conftest import contributors
from test_anticheat_actions import NOW, _FakeNode, _Pool, _Store, make_ctx

from test_webui_write_pause import (  # noqa: F401 - fixtures imported on purpose
    Cluster, build, clean_registry, client, config_dir, recording_bot, server, sign_in, token_of,
)

SERVER_A = "SRS-A"
SERVER_B = "SRS-B"
SERVER_C = "SRS-C"


class _AuditBot:
    async def audit(self, event, server=None, actor=None):
        return None


@pytest.fixture(autouse=True)
def _audit_bot(monkeypatch):
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: _AuditBot())


def _server(name, managed_by=None, node=None):
    return types.SimpleNamespace(
        name=name,
        locals={"managed_by": list(managed_by)} if managed_by else {},
        node=node if node is not None else _FakeNode(),
        instance=types.SimpleNamespace(home="/srv/inst"),
    )


def _seed(store: _Store, *, include_c: bool = True) -> None:
    store.add_player("ucid-a", "Pilot A")
    store.add_player("ucid-b", "Pilot B")
    store.add_session(1, "ucid-a", SERVER_A, "Mission A")
    store.add_session(2, "ucid-b", SERVER_B, "Mission B")
    store.add_flag(10, "ucid-a", 1, score=3.0, note="A detail")
    store.add_flag(20, "ucid-b", 2, score=2.0, note="B detail")
    store.add_evidence(1, "envelope")
    store.add_evidence(2, "fuel")
    store.add_screenshot(100, 1, "ucid-a", path="/srv/a/shot.png")
    store.add_screenshot(200, 2, "ucid-b", path="/srv/b/shot.png")
    store.add_incident(7, SERVER_A, mission_name="Mission A", detail="INCIDENT-A")
    store.add_incident(8, SERVER_B, mission_name="Mission B", detail="INCIDENT-B")
    if include_c:
        store.add_player("ucid-c", "Pilot C")
        store.add_session(3, "ucid-c", SERVER_C, "Mission C")
        store.add_flag(30, "ucid-c", 3, score=1.0, note="C detail")
        store.add_evidence(3, "gun_range")
        store.add_incident(9, SERVER_C, mission_name="Mission C", detail="INCIDENT-C")


@pytest.fixture
def store() -> _Store:
    store = _Store()
    _seed(store)
    return store


@pytest.fixture
def pool(store) -> _Pool:
    return _Pool(store)


def _scoped_ctx(pool, scope, *, extra_server=None):
    """A context whose bus carries A and B (and optionally C), with *scope* applied."""
    servers = {SERVER_A: _server(SERVER_A, ["Host A"]),
               SERVER_B: _server(SERVER_B, ["Host B"])}
    if extra_server is not None:
        servers[SERVER_C] = extra_server
    ctx = make_ctx(pool, servers=servers)
    ctx._scope = scope
    return ctx


# ------------------------------------------------------------------ the actions


@pytest.mark.asyncio
async def test_a_scoped_manager_sees_only_their_servers_findings_and_incidents(pool):
    ctx = _scoped_ctx(pool, Scope.restricted(["Host A"]))

    queue = await anticheat_queue(ctx)
    assert queue.success
    assert [row["id"] for row in queue.data["flags"]] == [10]

    filtered = await anticheat_queue(ctx, server=SERVER_B)
    assert filtered.success and filtered.data["flags"] == []

    visible_count = len(queue.data["flags"])
    assert visible_count == 1, "the queued count must match the visible rows"

    incidents = await anticheat_incidents(ctx)
    assert incidents.success
    assert [row["id"] for row in incidents.data["incidents"]] == [7]

    servers = await anticheat_servers(ctx)
    assert servers.success
    assert servers.data["servers"] == [SERVER_A], "filter options name only in-scope servers"


@pytest.mark.asyncio
async def test_root_without_a_scope_and_admin_see_every_server(pool):
    for ctx in (make_ctx(pool, servers={SERVER_A: _server(SERVER_A, ["Host A"])}),
                _scoped_ctx(pool, Scope.everything())):
        queue = await anticheat_queue(ctx)
        assert sorted(row["id"] for row in queue.data["flags"]) == [10, 20, 30]
        incidents = await anticheat_incidents(ctx)
        assert sorted(row["id"] for row in incidents.data["incidents"]) == [7, 8, 9]
        servers = await anticheat_servers(ctx)
        assert sorted(servers.data["servers"]) == [SERVER_A, SERVER_B, SERVER_C]
        finding = await anticheat_finding(ctx, flag_id=20)
        assert finding.success and finding.data["session"]["server_name"] == SERVER_B
        incident = await anticheat_incident(ctx, id=8)
        assert incident.success and incident.data["incident"]["server_name"] == SERVER_B


@pytest.mark.asyncio
async def test_a_foreign_finding_incident_and_screenshot_are_refused_like_a_missing_id(pool):
    node_b = _FakeNode()
    servers = {SERVER_A: _server(SERVER_A, ["Host A"]),
               SERVER_B: _server(SERVER_B, ["Host B"], node=node_b)}
    ctx = make_ctx(pool, servers=servers)
    ctx._scope = Scope.restricted(["Host A"])

    foreign = await anticheat_finding(ctx, flag_id=20)
    missing = await anticheat_finding(ctx, flag_id=999)
    assert foreign.success is False and missing.success is False
    assert foreign.code == missing.code == NOT_FOUND
    assert foreign.message == "No finding with id 20."
    assert foreign.message.replace("20", "{id}") == missing.message.replace("999", "{id}")

    foreign_incident = await anticheat_incident(ctx, id=8)
    missing_incident = await anticheat_incident(ctx, id=999)
    assert foreign_incident.code == missing_incident.code == NOT_FOUND
    assert foreign_incident.message.replace("8", "{id}") == \
        missing_incident.message.replace("999", "{id}")

    foreign_shot = await anticheat_screenshot(ctx, screenshot_id=200)
    missing_shot = await anticheat_screenshot(ctx, screenshot_id=999)
    assert foreign_shot.code == missing_shot.code == NOT_FOUND
    assert foreign_shot.content == b""
    assert node_b.calls == [], "a foreign screenshot must never reach its server node"
    assert foreign_shot.message.replace("200", "{id}") == \
        missing_shot.message.replace("999", "{id}")

    own_shot = await anticheat_screenshot(ctx, screenshot_id=100)
    assert own_shot.success and own_shot.content


@pytest.mark.asyncio
async def test_a_foreign_decide_is_refused_without_writing(store, pool):
    ctx = _scoped_ctx(pool, Scope.restricted(["Host A"]))

    foreign = await anticheat_decide(ctx, flag_id=20, decision="dismiss")
    missing = await anticheat_decide(ctx, flag_id=999, decision="dismiss")
    assert foreign.success is False and foreign.code == NOT_FOUND
    assert foreign.code == missing.code
    assert foreign.message == "No finding with id 20."
    assert store.flags[20]["status"] == "open", "a foreign decision must change nothing"

    own = await anticheat_decide(ctx, flag_id=10, decision="dismiss")
    assert own.success
    assert store.flags[10]["status"] == "dismiss"


@pytest.mark.asyncio
async def test_a_cluster_scope_keeps_untagged_servers_and_hides_a_foreign_tagged_one(pool):
    ctx = _scoped_ctx(pool, Scope.cluster(["Host A"]), extra_server=_server(SERVER_C))
    queue = await anticheat_queue(ctx)
    assert sorted(row["id"] for row in queue.data["flags"]) == [10, 30]
    servers = await anticheat_servers(ctx)
    assert sorted(servers.data["servers"]) == [SERVER_A, SERVER_C]


# ------------------------------------------------------------------ the console page


REAL_ACTIONS = {
    "anticheat_queue": (anticheat_queue, "read"),
    "anticheat_finding": (anticheat_finding, "read"),
    "anticheat_incidents": (anticheat_incidents, "read"),
    "anticheat_incident": (anticheat_incident, "read"),
    "anticheat_servers": (anticheat_servers, "read"),
    "anticheat_screenshot": (anticheat_screenshot, "read"),
    "anticheat_decide": (anticheat_decide, "write"),
}


@pytest.fixture
def real_actions():
    saved_actions = dict(actions_module._ACTIONS)
    saved_kinds = dict(actions_module._ACTION_KINDS)
    for name, (fn, kind) in REAL_ACTIONS.items():
        actions_module._ACTIONS[name] = fn
        actions_module._ACTION_KINDS[name] = kind
    try:
        yield
    finally:
        actions_module._ACTIONS.clear()
        actions_module._ACTIONS.update(saved_actions)
        actions_module._ACTION_KINDS.clear()
        actions_module._ACTION_KINDS.update(saved_kinds)


@pytest.fixture(autouse=True)
def clean_contributors():
    contributors.set_contributors({})
    yield
    contributors.set_contributors({})


@pytest.fixture
def fake_web_pool(monkeypatch):
    store = _Store()
    _seed(store, include_c=False)
    monkeypatch.setattr(db_pool, "pool", lambda: _Pool(store))
    return store


def _scope_app(config_dir):
    contributors.set_contributors({anticheat_page.OWNER: anticheat_page.register_pages})
    cluster = Cluster([server(SERVER_A, ["Host A"]), server(SERVER_B, ["Host B"])])
    return build(config_dir, cluster)


@pytest.mark.asyncio
async def test_the_page_shows_a_scoped_manager_only_their_servers_rows(
        config_dir, clean_registry, real_actions, fake_web_pool):
    app = _scope_app(config_dir)
    async with client(app) as http:
        await sign_in(http, "mod1")          # DCS Admin, declared scope Host A
        response = await http.get(anticheat_page.QUEUE_PATH)
    assert response.status_code == 200, response.text[:400]
    body = response.text
    assert "Pilot A" in body and SERVER_A in body and "Mission A" in body
    assert "Pilot B" not in body and SERVER_B not in body and "Mission B" not in body
    assert "INCIDENT-A" in body and "INCIDENT-B" not in body
    assert 'href="/anticheat/finding/10"' in body
    assert 'href="/anticheat/finding/20"' not in body
    assert '<option value="SRS-A"' in body
    assert '<option value="SRS-B"' not in body
    assert "1 open findings across 1 players and 1 servers" in body


@pytest.mark.asyncio
async def test_root_with_no_scope_sees_every_server_on_the_page(
        config_dir, clean_registry, real_actions, fake_web_pool):
    app = _scope_app(config_dir)
    async with client(app) as http:
        await sign_in(http, "specialk")      # Admin: unscoped
        response = await http.get(anticheat_page.QUEUE_PATH)
        finding = await http.get(anticheat_page.FINDING_PATH.format(flag_id=20))
    assert response.status_code == 200, response.text[:400]
    body = response.text
    assert "Pilot A" in body and "Pilot B" in body
    assert SERVER_A in body and SERVER_B in body
    assert '<option value="SRS-A"' in body and '<option value="SRS-B"' in body
    assert "2 open findings across 2 players and 2 servers" in body
    assert finding.status_code == 200, "root opens a finding on any server"


@pytest.mark.asyncio
async def test_a_foreign_url_is_refused_exactly_like_a_nonexistent_id(
        config_dir, clean_registry, real_actions, fake_web_pool):
    app = _scope_app(config_dir)
    async with client(app) as http:
        await sign_in(http, "mod1")
        finding_foreign = await http.get(anticheat_page.FINDING_PATH.format(flag_id=20))
        finding_missing = await http.get(anticheat_page.FINDING_PATH.format(flag_id=999))
        clip_foreign = await http.get("/anticheat/finding/20/clip/1")
        clip_missing = await http.get("/anticheat/finding/999/clip/1")
        shot_foreign = await http.get(anticheat_page.SCREENSHOT_PATH.format(screenshot_id=200))
        shot_missing = await http.get(anticheat_page.SCREENSHOT_PATH.format(screenshot_id=999))
        incident_foreign = await http.get(
            anticheat_page.INCIDENT_PATH.format(incident_id=8))
        incident_missing = await http.get(
            anticheat_page.INCIDENT_PATH.format(incident_id=999))
        toggle = token_of((await http.get(anticheat_page.FINDING_PATH.format(flag_id=10))).text)
        collect = await http.post(anticheat_page.CLIP_COLLECT_PATH.format(flag_id=20),
                                  data={"_csrf_token": toggle})
        collect_missing = await http.post(
            anticheat_page.CLIP_COLLECT_PATH.format(flag_id=999), data={"_csrf_token": toggle})
        decide = await http.post(
            anticheat_page.DECIDE_PATH.format(flag_id=20),
            data={"_csrf_token": toggle, "decision": "dismiss"})
    assert finding_foreign.status_code == finding_missing.status_code == 404
    assert finding_foreign.text == finding_missing.text
    assert clip_foreign.status_code == clip_missing.status_code == 404
    assert clip_foreign.text == clip_missing.text
    assert shot_foreign.status_code == shot_missing.status_code == 404
    assert shot_foreign.text == shot_missing.text
    assert incident_foreign.status_code == incident_missing.status_code == 404
    assert incident_foreign.text == incident_missing.text
    assert collect.status_code == collect_missing.status_code == 404
    assert collect.text == collect_missing.text
    assert decide.status_code == 303
    assert decide.headers["location"] == f"/anticheat/finding/20"
    assert fake_web_pool.flags[20]["status"] == "open", "a foreign decision wrote nothing"
