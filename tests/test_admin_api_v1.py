"""The node surface of ``/api/v1``: the node key on ``/servers``, the NODE gate, four control rows.

Every test here drives the REAL transport — ``RestAPI.register_routes`` mounts the discovery-built
router, the guard runs as the route's own FastAPI dependency, and the actions are the shipped admin
ones over node / engine doubles. Pinned:

* each of the four node paths is mounted under ``/api/v1`` with ``Risk.NODE``, and no other node
  action gained a row (``upgrade_node``, ``add_server``, ``delete_server``, ``update_dcs`` and the
  extension pair stay out);
* the class floor holds on every one of them: no credential is a 401, an api key only is a 403, a
  JWT-bearing caller reaches the action;
* a configured ``security: {remote: none}`` cannot lower that floor (the ``max`` rule), and a
  stricter ``{remote: jwt}`` still works;
* ``maintenance``, ``clear_all`` and ``force`` reach their actions unchanged — asserted on the
  arguments the action hands the engine's own doubles, which is what proves the transport adds no
  lock and no rewritten semantics;
* the NODE rows are MCP-invisible at both levels;
* ``/servers`` rows carry ``node`` in BOTH fleet reads, and a node-less server answers ``""``.

No credential and no api key produce NO log line: the guard's refusal is the HTTP answer alone (the
one credential that IS logged is a malformed bearer, which the verifier reports). Both pinned below.
"""
from __future__ import annotations

import logging
import sys
import time
import types
from typing import Any, cast

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI

import core.actions as actions_module
import plugins.restapi.api_v1 as api_v1
from conftest import asgi_client, permissions
from core import DEFAULT_TAG, Status
from core.action_surface import Risk, endpoint_rows, reset_endpoints
from core.actions import discover_actions
from core.data.maintenance import PowerOffOutcome, PowerOnOutcome
from plugins.restapi.commands import RestAPI
from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier, Level

#: The four rows this surface owns — (verb, relative path, action). Nothing else is a node row.
NODE_ROWS: tuple[tuple[str, str, str], ...] = (
    ("POST", "/nodes/{node_name}/restart", "restart_node"),
    ("POST", "/nodes/{node_name}/offline", "take_node_offline"),
    ("POST", "/nodes/{node_name}/online", "bring_node_online"),
    ("POST", "/nodes/{node_name}/shutdown", "shutdown_node"),
)

#: The node actions this surface deliberately does NOT expose.
WITHHELD_NODE_ACTIONS = frozenset({
    "upgrade_node", "add_server", "delete_server", "update_dcs",
    "enable_extension", "disable_extension",
})

API_KEY = "test-api-key"
SHARED_KEY = "the-shared-token-key"
KID = "test-kid"

#: The asymmetric key pair the fake JWKS client hands out (JWKS entries are asymmetric only).
_RSA_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_RSA_PUBLIC_KEY = _RSA_PRIVATE_KEY.public_key()
JWKS_URL = "https://jwks.invalid/.well-known/jwks.json"
NODE_NAME = "NODE-1"

#: loopback open, remote strict — the node floor outranks both for its own rows.
CONFIG: dict[str, Any] = {
    "auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
    "security": {"default": {"local": "none", "trusted": "api_key", "remote": "jwt"}},
}


# ------------------------------------------------------------------------------- the credentials

class _FakeJWKClient:
    """``jwt.PyJWKClient`` without the JWKS fetch, so a bearer token verifies offline."""

    def __init__(self, url: str):
        self.url = url

    def get_signing_key(self, kid: str):
        if kid != KID:
            raise KeyError(f"no such kid: {kid}")
        return types.SimpleNamespace(key=_RSA_PUBLIC_KEY, algorithm_name="RS256")


def _token(*, key: str = SHARED_KEY, kid: str = KID) -> str:
    now = int(time.time())
    return jwt.encode({"key": key, "sub": "node-api", "aud": "dcssb",
                       "iat": now, "exp": now + 3600},
                      _RSA_PRIVATE_KEY, algorithm="RS256", headers={"kid": kid})


#: the headers a JWT-bearing caller sends
def jwt_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_token()}"}


@pytest.fixture(autouse=True)
def offline_jwks(monkeypatch):
    """The verifier builds ``jwt.PyJWKClient`` from the config; serve it the local key."""
    monkeypatch.setattr(jwt, "PyJWKClient", _FakeJWKClient)


# ------------------------------------------------------------------------------- test doubles

class NodeDouble:
    """A node shaped where the node actions look: the two process verbs, and the update guard."""

    def __init__(self, name: str = NODE_NAME):
        self.name = name
        self.calls: list[str] = []
        self.updating = False

    async def restart(self):
        self.calls.append("restart")

    async def shutdown(self):
        self.calls.append("shutdown")

    async def dcs_update_in_progress(self) -> bool:
        return self.updating


class ServerDouble:
    """A server shaped where the power pair looks: a name, a status, and the node it lives on."""

    def __init__(self, name: str = "SRS-1", status=Status.RUNNING, node: Any = None):
        self.name = name
        self.display_name = name
        self.status = status
        self.node = node
        self.locals: dict = {}
        self.current_mission = None
        self.maintenance = False

    def get_active_players(self, **kwargs):
        return []


class EngineState:
    """What the doubled maintenance engine recorded: the manager calls and the power record."""

    def __init__(self):
        self.managers: list[ManagerDouble] = []
        self.recorded: dict[str, dict] = {}
        self.cleared: list[str] = []
        self.record: Any = None

    @property
    def last(self) -> "ManagerDouble":
        return self.managers[-1]


class ManagerDouble:
    """``ServerMaintenanceManager`` doubled: it records the arguments the action hands it."""

    state: EngineState

    def __init__(self, node: Any):
        self.node = node
        self.calls: list[tuple] = []
        ManagerDouble.state.managers.append(self)

    @staticmethod
    def in_service(server: Any) -> bool:
        return getattr(server, "status", None) not in (Status.SHUTDOWN, Status.UNREGISTERED)

    async def power_off(self, servers, *, flag: bool = True, stop: bool | None = None):
        self.calls.append(("power_off", list(servers), flag, stop))
        return PowerOffOutcome(handled=list(servers), stopped=list(servers),
                               flagged=list(servers) if flag else [], already_flagged=[], failed=[])

    async def power_on(self, servers, *, clear=(), start=(), **kwargs):
        self.calls.append(("power_on", list(servers), list(clear), list(start)))
        return PowerOnOutcome(cleared=list(clear), started=[], skipped=[])


# ---------------------------------------------------------------------------------- the harness


@pytest.fixture
def admin_rows():
    """The admin and mission rows through the REAL discovery path, with process state restored."""
    saved_registry = dict(actions_module.action_registry())
    saved_kinds = dict(actions_module._ACTION_KINDS)
    saved_rows = endpoint_rows()
    popped = ("plugins.admin.actions", "plugins.admin.api",
              "plugins.mission.actions", "plugins.mission.api")
    for name in popped:
        sys.modules.pop(name, None)
    actions_module._ACTIONS.clear()
    actions_module._ACTION_KINDS.clear()
    reset_endpoints()
    discover_actions(["admin", "mission"])
    from core.action_surface import discover_endpoints

    discovered = discover_endpoints(["admin", "mission"])
    try:
        yield discovered
    finally:
        reset_endpoints()
        if saved_rows:
            from core.action_surface import register_endpoint

            for row in saved_rows:
                register_endpoint(row)
        for name in popped:
            sys.modules.pop(name, None)
        actions_module._ACTIONS.clear()
        actions_module._ACTIONS.update(saved_registry)
        actions_module._ACTION_KINDS.clear()
        actions_module._ACTION_KINDS.update(saved_kinds)


@pytest.fixture
def engine(monkeypatch, admin_rows):
    """Double the engine the two power actions drive, on the module discovery just imported."""
    module = sys.modules["plugins.admin.actions"]
    state = EngineState()
    ManagerDouble.state = state
    monkeypatch.setattr(module, "ServerMaintenanceManager", ManagerDouble)
    monkeypatch.setattr(module, "record_power_off",
                        lambda name, **kwargs: state.recorded.setdefault(name, kwargs))
    monkeypatch.setattr(module, "power_record", lambda name: state.record)
    monkeypatch.setattr(module, "clear_power_record",
                        lambda name: state.cleared.append(name))
    return state


@pytest.fixture
def audit_bot(monkeypatch):
    """Make the audit seam's sink resolvable, so a write's entry is visible and counted."""
    entries: list[dict] = []

    async def audit(event, server=None, **kwargs):
        entries.append({"event": event, "server": server, "actor": kwargs.get("actor")})

    monkeypatch.setattr(actions_module, "_resolve_bot",
                        lambda ctx: types.SimpleNamespace(audit=audit))
    return entries


def plugin_for(app: FastAPI, *, config: dict | None = None, node: Any = None,
               servers=()) -> RestAPI:
    """The plugin's registration surface, without its bot-side constructor."""
    node = node if node is not None else NodeDouble()
    api = object.__new__(RestAPI)
    api.locals = {DEFAULT_TAG: config} if config is not None else {}
    api.log = logging.getLogger("tests.admin.v1")
    api.app = app
    api.router = None
    api._included = []
    api._included_v1 = []
    api._config = {}
    api.eventlistener = None
    api.__cog_name__ = "RestAPI"
    api.node = cast(Any, types.SimpleNamespace(plugins=["admin", "mission"]))
    api.bus = cast(Any, types.SimpleNamespace(
        servers={server.name: server for server in servers},
        nodes={node.name: node},
        node=types.SimpleNamespace(instances={})))
    api.bot = cast(Any, types.SimpleNamespace(servers={}))
    return api


def mounted(*, config: dict | None = None, node: Any = None,
            servers=()) -> tuple[FastAPI, RestAPI]:
    """An app, and the plugin instance that mounted both surfaces on it."""
    app = FastAPI()
    api = plugin_for(app, config=config, node=node, servers=servers)
    api.register_routes()
    return app, api


def remote_client(app: FastAPI):
    """A client whose peer address is NOT loopback, so the ``remote`` requirement applies."""
    import httpx

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app,
                                                         client=("203.0.113.9", 40000)),
                             base_url="https://testserver")


def v1_paths(app: FastAPI) -> list[str]:
    """Every path the app answers under ``/api/v1``, through the include wrappers."""
    return [route.path for route in permissions._walk_routes(app)
            if getattr(route, "path", "").startswith(api_v1.PREFIX)]


def _logged(caplog) -> list[str]:
    """The refusal log lines of THIS application, without httpx's own request transcript."""
    return [record.getMessage() for record in caplog.records
            if not record.name.startswith(("httpx", "httpcore"))]


def url(path: str) -> str:
    """The mounted URL of a row path, with the node segment filled in."""
    return f"{api_v1.PREFIX}{path}".replace("{node_name}", NODE_NAME)


# ---------------------------------------------- 1. the four rows, and nothing else, are mounted


def test_the_four_node_rows_are_mounted_with_the_node_class(admin_rows):
    declared = {(row.method, row.path): row for row in admin_rows}
    app, _ = mounted(config=CONFIG, servers=[ServerDouble()])
    mounted_paths = v1_paths(app)

    assert mounted_paths, "the mount installed no v1 route at all"
    for method, path, action in NODE_ROWS:
        row = declared[(method, path)]
        assert row.action == action
        assert Risk(row.risk) is Risk.NODE, row
        assert row.min_auth == "", "the class floor is not repeated per row"
        assert row.tags == ("Nodes",), row
        assert f"{api_v1.PREFIX}{path}" in mounted_paths, f"{path} is not mounted"


def test_no_withheld_node_action_gained_a_row(admin_rows):
    """Upgrade, the instance pair, the DCS update and the extension pair stay out of this surface."""
    declared = {row.action for row in admin_rows if Risk(row.risk) is Risk.NODE}

    assert declared == {action for _method, _path, action in NODE_ROWS}
    assert not declared & WITHHELD_NODE_ACTIONS


# ------------------------------------------------------------ 2. the floor on every one of them


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,action", NODE_ROWS, ids=[p.rsplit("/", 1)[-1] for _m, p, _a in NODE_ROWS])
async def test_no_credential_is_401_on_every_node_row(admin_rows, caplog, method, path, action):
    node = NodeDouble()
    server = ServerDouble(node=node)
    app, _ = mounted(config=CONFIG, node=node, servers=[server])

    with caplog.at_level(logging.DEBUG):
        caplog.clear()          # the mount's own INFO line is not this request's answer
        async with asgi_client(app) as client:
            response = await client.request(method, url(path))

    assert response.status_code == 401
    assert response.json() == {"detail": api_v1.UNAUTHENTICATED}
    assert response.headers["www-authenticate"] == "Bearer"
    assert node.calls == [], "the action ran for an unauthenticated caller"
    assert server.locals == {}
    assert _logged(caplog) == [], (
        "a missing credential is answered by the status alone; nothing is logged")


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,action", NODE_ROWS, ids=[p.rsplit("/", 1)[-1] for _m, p, _a in NODE_ROWS])
async def test_an_api_key_only_is_403_on_every_node_row(admin_rows, caplog, method, path, action):
    node = NodeDouble()
    app, _ = mounted(config=CONFIG, node=node, servers=[ServerDouble(node=node)])

    with caplog.at_level(logging.DEBUG):
        caplog.clear()
        async with asgi_client(app) as client:
            response = await client.request(method, url(path), headers={"X-API-Key": API_KEY})

    assert response.status_code == 403
    assert response.json() == {"detail": api_v1.INSUFFICIENT_LEVEL.format(
        presented="api_key", risk="node", required="jwt")}
    assert node.calls == []
    assert _logged(caplog) == [], (
        "an under-privileged credential is answered by the status alone; nothing is logged")


@pytest.mark.asyncio
async def test_a_malformed_bearer_is_401_and_is_the_one_refusal_that_is_logged(admin_rows, caplog):
    """The verifier names a credential it could not verify — the only refusal that logs.

    The name goes to the fail log only (``webservice_fail``); nothing reaches the main log.
    """
    node = NodeDouble()
    app, _ = mounted(config=CONFIG, node=node, servers=[ServerDouble(node=node)])

    with caplog.at_level(logging.INFO, logger="webservice_fail"):
        caplog.clear()
        async with asgi_client(app) as client:
            response = await client.post(url(NODE_ROWS[0][1]),
                                         headers={"Authorization": "Bearer not-a-token"})

    assert response.status_code == 401
    refusals = [record.getMessage() for record in caplog.records
                if record.name == "webservice_fail"]
    assert len(refusals) == 1, refusals
    assert 'reason="invalid bearer token"' in refusals[0], refusals
    assert "not-a-token" not in refusals[0], "the rejected credential reached the fail log"
    assert not [record for record in caplog.records
                if record.name == "services.webservice.api_auth"], "the fail line reached the main log"
    assert node.calls == []


# ---------------------------------------------------------------- 3. the JWT caller reaches them


@pytest.mark.asyncio
async def test_a_jwt_caller_restarts_and_shuts_the_node_down(admin_rows, audit_bot):
    node = NodeDouble()
    app, _ = mounted(config=CONFIG, node=node, servers=[ServerDouble(node=node)])

    async with asgi_client(app) as client:
        restarted = await client.post(url("/nodes/{node_name}/restart"), headers=jwt_headers())
        shut = await client.post(url("/nodes/{node_name}/shutdown"), headers=jwt_headers())

    assert restarted.status_code == 200
    assert restarted.json()["status"] == "ok"
    assert restarted.json()["message"] == f"Node '{NODE_NAME}' restarted."
    assert set(restarted.json()) == {"status", "message", "audit"}, (
        "the body is the action's own NodeControlResult envelope, not a flattening")
    assert restarted.json()["audit"] == "recorded"
    assert shut.status_code == 200
    assert shut.json()["message"] == f"Node '{NODE_NAME}' shut down."
    assert node.calls == ["restart", "shutdown"], "the JWT call never reached the node"
    assert [entry["actor"] for entry in audit_bot] == ["[api:jwt/node-api]"] * 2


@pytest.mark.asyncio
async def test_a_jwt_caller_takes_the_node_offline_and_online(admin_rows, engine, audit_bot):
    node = NodeDouble()
    server = ServerDouble(node=node)
    # the record the offline leaves: this process set the flag and stopped the server
    engine.record = types.SimpleNamespace(flagged=[server.name], stopped=[server.name])
    app, _ = mounted(config=CONFIG, node=node, servers=[server])

    async with asgi_client(app) as client:
        offline = await client.post(url("/nodes/{node_name}/offline"), headers=jwt_headers())
        online = await client.post(url("/nodes/{node_name}/online"), headers=jwt_headers())

    assert offline.status_code == 200
    assert offline.json()["status"] == "ok"
    assert offline.json()["message"] == f"Node '{NODE_NAME}': 1 server(s) marked as maintenance and stopped."
    assert online.status_code == 200
    assert online.json()["status"] == "ok"
    assert online.json()["message"] == (
        f"Node '{NODE_NAME}': 1 maintenance flag(s) cleared, 0 server(s) left for the scheduler "
        f"to start, 1 left alone (already running or still in maintenance).")
    assert [call[0] for manager in engine.managers for call in manager.calls] \
        == ["power_off", "power_on"]
    assert NODE_NAME in engine.recorded, "the offline was not recorded"
    assert engine.cleared == [NODE_NAME]


@pytest.mark.asyncio
async def test_an_unknown_node_is_the_actions_own_typed_refusal(admin_rows, engine, audit_bot):
    app, _ = mounted(config=CONFIG, servers=[ServerDouble()])

    async with asgi_client(app) as client:
        response = await client.post(f"{api_v1.PREFIX}/nodes/GHOST-1/restart",
                                     headers=jwt_headers())

    assert response.status_code == 400
    assert response.json()["status"] == "error"
    assert response.json()["message"] == "Node 'GHOST-1' is offline or unknown."


# ------------------------------------------- 4. a configured value cannot lower the node floor


def test_a_remote_none_cannot_lower_the_node_floor_at_the_guard(admin_rows):
    """``required_level`` is ``max``: the class floor survives a ``remote: none``."""
    config = dict(CONFIG, endpoints={"v1/nodes/{node_name}/offline": {
        "security": {"remote": "none"}}})
    app, api = mounted(config=config, servers=[ServerDouble()])
    verifier = api and ApiVerifier(ApiAuthPolicy.from_plugin_config(api.get_config()))
    guard = api_v1.TransportGuard(verifier, api)
    row = next(row for row in endpoint_rows()
               if row.method == "POST" and row.path == "/nodes/{node_name}/offline")

    assert guard.required_level(row, "remote") is Level.JWT
    assert guard.required_level(row, "local") is Level.JWT


@pytest.mark.asyncio
async def test_a_remote_none_still_refuses_and_a_remote_jwt_still_works(admin_rows, engine):
    node = NodeDouble()
    lower = dict(CONFIG, endpoints={"v1/nodes/{node_name}/offline": {
        "security": {"remote": "none"}}})
    app, _ = mounted(config=lower, node=node, servers=[ServerDouble(node=node)])

    async with remote_client(app) as client:
        anonymous = await client.post(url("/nodes/{node_name}/offline"))
        with_key = await client.post(url("/nodes/{node_name}/offline"),
                                     headers={"X-API-Key": API_KEY})
        with_jwt = await client.post(url("/nodes/{node_name}/offline"), headers=jwt_headers())

    assert anonymous.status_code == 401, "the configured 'none' lowered the class floor"
    assert anonymous.json() == {"detail": api_v1.UNAUTHENTICATED}
    assert with_key.status_code == 403
    assert with_key.json() == {"detail": api_v1.INSUFFICIENT_LEVEL.format(
        presented="api_key", risk="node", required="jwt")}
    assert with_jwt.status_code == 200

    stricter = dict(CONFIG, endpoints={"v1/nodes/{node_name}/offline": {
        "security": {"remote": "jwt"}}})
    strict_app, _ = mounted(config=stricter, node=NodeDouble(), servers=[])
    async with remote_client(strict_app) as client:
        still_refused = await client.post(url("/nodes/{node_name}/offline"))
        accepted = await client.post(url("/nodes/{node_name}/offline"), headers=jwt_headers())

    assert still_refused.status_code == 401
    assert accepted.status_code == 200


# ------------------------------------------------- 5. the three options reach their own actions


@pytest.mark.asyncio
async def test_maintenance_false_reaches_the_offline_action(admin_rows, engine):
    """``maintenance`` off stops the servers and touches no flag — the argument, not a rewrite."""
    node = NodeDouble()
    server = ServerDouble(node=node)
    app, _ = mounted(config=CONFIG, node=node, servers=[server])

    async with asgi_client(app) as client:
        response = await client.post(url("/nodes/{node_name}/offline"),
                                     headers=jwt_headers(), json=False)

    assert response.status_code == 200
    assert response.json()["message"] == f"Node '{NODE_NAME}': 1 server(s) stopped, no maintenance flag was set."
    assert engine.last.calls == [("power_off", [server], False, True)], engine.last.calls
    assert engine.recorded[NODE_NAME]["flagged"] == []


@pytest.mark.asyncio
async def test_maintenance_defaults_to_true_and_is_passed_as_such(admin_rows, engine):
    node = NodeDouble()
    app, _ = mounted(config=CONFIG, node=node, servers=[ServerDouble(node=node)])

    async with asgi_client(app) as client:
        response = await client.post(url("/nodes/{node_name}/offline"), headers=jwt_headers())

    assert response.status_code == 200
    assert engine.last.calls[0][2] is True, "the default the action documents did not reach it"


@pytest.mark.asyncio
async def test_clear_all_reaches_the_online_action(admin_rows, engine):
    """``clear_all`` is the forced clear: it is the argument the action is handed, and it clears."""
    node = NodeDouble()
    server = ServerDouble(node=node, status=Status.SHUTDOWN)
    app, _ = mounted(config=CONFIG, node=node, servers=[server])

    async with asgi_client(app) as client:
        response = await client.post(url("/nodes/{node_name}/online"),
                                     headers=jwt_headers(), json=True)

    assert response.status_code == 200
    assert "maintenance flag(s) cleared (forced)" in response.json()["message"]
    assert engine.last.calls == [("power_on", [server], [server], [])], engine.last.calls
    assert engine.cleared == [NODE_NAME]


@pytest.mark.asyncio
async def test_force_reaches_the_lifecycle_guard_instead_of_a_new_lock(admin_rows, audit_bot):
    """While a DCS update is in flight: refused without ``force``, run WITH it — no transport lock."""
    node = NodeDouble()
    node.updating = True
    app, _ = mounted(config=CONFIG, node=node, servers=[])

    async with asgi_client(app) as client:
        refused = await client.post(url("/nodes/{node_name}/restart"), headers=jwt_headers())

    assert refused.status_code == 400
    assert refused.json()["message"] == _update_refusal("restart")
    assert node.calls == [], "the in-flight guard refused before the node was touched"

    async with asgi_client(app) as client:
        forced = await client.post(url("/nodes/{node_name}/restart"),
                                   headers=jwt_headers(), json=True)

    assert forced.status_code == 200
    assert forced.json()["message"] == f"Node '{NODE_NAME}' restarted."
    assert node.calls == ["restart"], "force did not reach the action's own guard"


def _update_refusal(method: str) -> str:
    """The engine's one refusal sentence, as the action words it."""
    module = sys.modules["plugins.admin.actions"]
    return module.DCS_UPDATE_REFUSAL.format(node=NODE_NAME, method=method)


# ------------------------------------------------------------ 6. the NODE rows are agent-invisible


def test_the_node_rows_are_mcp_invisible_at_both_levels(admin_rows):
    from services.mcpservice.tools import visible

    rows = [row for row in admin_rows if Risk(row.risk) is Risk.NODE]
    assert len(rows) == len(NODE_ROWS)

    for row in rows:
        assert visible(row, "read") is False, row
        assert visible(row, "control") is False, (
            "a NODE row reached the control tool list - the class is not in VISIBLE_RISKS")


# ------------------------------------------------ 7. /servers names the node in both fleet reads


@pytest.mark.asyncio
async def test_both_fleet_reads_carry_the_node_the_server_lives_on(admin_rows):
    node = NodeDouble()
    app, _ = mounted(config=CONFIG, node=node,
                     servers=[ServerDouble("SRS-1", Status.RUNNING, node=node)])

    async with asgi_client(app) as client:
        fleet = await client.get("/api/v1/servers")
        one = await client.get("/api/v1/servers/SRS-1")

    assert fleet.status_code == 200
    assert fleet.json()["servers"] == [
        {"name": "SRS-1", "node": NODE_NAME, "status": Status.RUNNING.value,
         "mission": None, "map": None, "players_online": 0}]
    assert one.status_code == 200
    assert one.json()["server"]["node"] == NODE_NAME


@pytest.mark.asyncio
async def test_a_node_less_server_answers_an_empty_node_rather_than_raising(admin_rows):
    app, _ = mounted(config=CONFIG, servers=[ServerDouble("TRAIN-1", Status.STOPPED, node=None)])

    async with asgi_client(app) as client:
        fleet = await client.get("/api/v1/servers")
        one = await client.get("/api/v1/servers/TRAIN-1")

    assert fleet.status_code == 200
    assert fleet.json()["servers"][0]["node"] == ""
    assert one.status_code == 200
    assert one.json()["server"]["node"] == ""
