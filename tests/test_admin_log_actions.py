"""The four log rows of ``/api/v1``: the actions, the declared rows, and the REAL mount.

Every HTTP test drives the shipped surface — ``RestAPI.register_routes`` discovers the plugin's
rows, builds the guard from the plugin's own ``DEFAULT`` config block and mounts the routes — so
what a client would get, these tests get. The node is a double that keeps its files in memory with
``NodeImpl``'s window semantics AND records every read it is asked for, which is what lets the
refusal of a name outside the listing be checked as "no byte was read", not merely as a status.

Pinned here:

* the four rows the discovery yields, with their class, their credential floor and ``mcp=False``;
* a listing and a read over each of the two logs, through the ASGI client with an API key;
* ``lines=`` bounds the answer, and above the reader's own maximum it is clamped, not refused;
* the filter reaches the reader (``level=``, repeated ``contains=``), and the cursor continues a read;
* no credential is a 401 on EVERY row, even where ``security.default.local`` is ``none``;
* a ``file`` the listing does not carry is a 404 carrying ``code=not_found``, the message names it,
  and the double records NO read of it — neither a ``../`` escape, nor an absolute path, nor a name
  from another directory;
* a refusal the action states no code for (an unknown node, an unreadable file) stays a 400 and
  reaches the wire without a ``code`` key;
* an unknown node and an unknown server are typed refusals, and an unknown ``server_name`` is the
  mount's own 404 decided before the action runs.
"""
from __future__ import annotations

import fnmatch
import logging
import posixpath
import sys
import types
from typing import Any, cast

import pytest
from fastapi import FastAPI

import core.actions as actions_module
from conftest import asgi_client
from core import DEFAULT_TAG
from core.action_surface import Risk, discover_endpoints, endpoint_rows, register_endpoint, \
    reset_endpoints
from core.actions import ActionContext, discover_actions
from plugins.restapi.commands import RestAPI

#: the static key every test that needs one presents
API_KEY = "test-key"

#: loopback is left OPEN, which is what the legacy surface does by default — the PERSONAL class
#: floor is what must still demand a key, so this config is the hard case rather than the easy one
CONFIG: dict = {"auth": {"api_key": API_KEY},
                "security": {"default": {"local": "none", "trusted": "api_key", "remote": "jwt"}}}

#: The harness node's files, relative to its own working directory.
SERVER_HOME = "instances/SRS-1"
DCS_LOG = f"{SERVER_HOME}/Logs/dcs.log"
DCS_OLD = f"{SERVER_HOME}/Logs/dcs.log.old"
DCS_COPY = f"{SERVER_HOME}/Logs/dcs-20261018-100500.log"
BOT_LOG = "logs/dcssb-node1.log"
BOT_OLD = "logs/dcssb-node1.log.1"
SECRET = "instances/SRS-1/secret.txt"


def bot_line(n: int, level: str = "INFO", minute: int = 0) -> str:
    """One line of the bot's own log (``asctime.msecs LEVEL\\tmessage``)."""
    return f"2026-10-18 10:{minute:02d}:{n % 60:02d}.{n % 1000:03d} {level}\tmessage {n}\n"


def dcs_line(n: int, level: str = "INFO") -> str:
    """One line of a DCS log (``asctime LEVEL    UNIT (Thread): message``)."""
    return f"2026-10-18 10:00:{n % 60:02d}.{n % 1000:03d} {level:<8}APP (Main): event {n}\n"


class FakeNode:
    """A node double: in-memory files, ``NodeImpl``'s window arithmetic, every call recorded.

    ``identity`` is constant, so a read that is followed by another one sees the same file; a
    route test that needs a rotation stages two files instead.
    """

    def __init__(self, name: str = "node1"):
        self.name = name
        #: the master's in-process registry: a node resolves ITSELF through this mapping
        self.all_nodes: dict = {name: self}
        self.files: dict[str, bytearray] = {}
        self.mtimes: dict[str, float] = {}
        self.config: dict = {"logging": {"utc": True}}
        #: every ``read_file_window`` path, in call order
        self.reads: list[str] = []
        #: every ``list_files`` (path, patterns), in call order
        self.listings: list[tuple[str, list[str]]] = []
        #: paths whose read raises ``PermissionError``
        self.unreadable: set[str] = set()

    def write(self, path: str, data: str | bytes) -> None:
        self.mtimes[path] = float(len(self.mtimes))
        self.files[path] = bytearray(data.encode() if isinstance(data, str) else data)

    def append(self, path: str, data: str) -> None:
        self.files[path] += data.encode()

    @staticmethod
    def _posix(path: str) -> str:
        """The product builds paths with ``os.path.join``; on Windows those carry backslashes while
        the in-memory keys here are POSIX-spelled, so normalise the separator before comparing."""
        return path.replace("\\", "/")

    async def read_file_window(self, path: str, *, length: int, offset: int | None = None,
                               behind: int | None = None):
        path = self._posix(path)
        self.reads.append(path)
        if path in self.unreadable:
            raise PermissionError(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        data = self.files[path]
        size = len(data)
        length = min(length, 1024 * 1024)
        if behind is not None:
            end = max(0, min(behind, size))
            start = max(0, end - length)
        else:
            start = min(offset or 0, size)
            end = min(size, start + length)
        return bytes(data[start:end]), size, "identity"

    async def list_files(self, path: str, *, pattern: str | list[str] = "*"):
        path = self._posix(path)
        patterns = [pattern] if isinstance(pattern, str) else list(pattern)
        self.listings.append((path, patterns))
        if path in self.unreadable:
            raise PermissionError(path)
        found = [(name, len(data), self.mtimes[name])
                 for name, data in self.files.items()
                 if posixpath.dirname(name) == path
                 and any(fnmatch.fnmatch(posixpath.basename(name), pat) for pat in patterns)]
        return sorted(found, key=lambda entry: entry[2], reverse=True)


class ServerDouble:
    """A server carrying the four facts the log actions read: its name, node, home and config."""

    def __init__(self, name: str, node: FakeNode, home: str, *, locals_: dict | None = None,
                 instance_locals: dict | None = None):
        self.name = name
        self.display_name = name
        self.node = node
        self.locals: dict = locals_ or {}
        self.instance = types.SimpleNamespace(name="instance1", home=home,
                                              locals=instance_locals or {})


# --------------------------------------------------------------------------------- the harness


def mounted(*, config: dict | None = None, node: FakeNode | None = None,
            servers=()) -> tuple[FastAPI, RestAPI, FakeNode]:
    """An app, and the plugin instance that mounted both surfaces on it."""
    app = FastAPI()
    node = node or FakeNode()
    api = object.__new__(RestAPI)
    api.locals = {DEFAULT_TAG: config if config is not None else CONFIG}
    api.log = logging.getLogger("tests.admin.logs")
    api.app = app
    api.router = None
    api._included = []
    api._included_v1 = []
    api._config = {}
    api.eventlistener = None
    api.__cog_name__ = "RestAPI"
    api.node = cast(Any, types.SimpleNamespace(plugins=["admin"], all_nodes={node.name: node}))
    api.bus = cast(Any, types.SimpleNamespace(
        servers={server.name: server for server in servers},
        node=types.SimpleNamespace(instances={})))
    api.bot = cast(Any, types.SimpleNamespace(servers={}))
    api.register_routes()
    return app, api, node


@pytest.fixture(autouse=True)
def admin_rows():
    """The admin plugin's rows through the REAL discovery, with process state restored."""
    saved_registry = dict(actions_module.action_registry())
    saved_kinds = dict(actions_module._ACTION_KINDS)
    saved_rows = endpoint_rows()
    for name in ("plugins.admin.actions", "plugins.admin.api"):
        sys.modules.pop(name, None)
    actions_module._ACTIONS.clear()
    actions_module._ACTION_KINDS.clear()
    reset_endpoints()
    discover_actions(["admin"])
    discovered = discover_endpoints(["admin"])
    try:
        yield discovered
    finally:
        reset_endpoints()
        if saved_rows:
            for row in saved_rows:
                register_endpoint(row)
        for name in ("plugins.admin.actions", "plugins.admin.api"):
            sys.modules.pop(name, None)
        actions_module._ACTIONS.clear()
        actions_module._ACTIONS.update(saved_registry)
        actions_module._ACTION_KINDS.clear()
        actions_module._ACTION_KINDS.update(saved_kinds)


def bot_log_only() -> FakeNode:
    """A node carrying one bot log, its rotation and an unrelated file in the same directory.

    The rotation is written FIRST so the live file is the newest, exactly as a running node has it.
    """
    node = FakeNode()
    node.write(BOT_OLD, bot_line(0))
    node.write(BOT_LOG, bot_line(1) + bot_line(2, "ERROR") + "Traceback (most recent call last):\n"
                "  File \"x.py\", line 1\nValueError: boom\n" + bot_line(3, "DEBUG"))
    node.write("logs/other.log", bot_line(9))
    return node


def dcs_log_files() -> FakeNode:
    """A node carrying a server's DCS log, the previous one and the bot's shutdown copy."""
    node = FakeNode()
    node.write(DCS_LOG, "=== Log opened UTC 2026-10-18 10:00:00\n"
                "2026-10-18 10:00:01.000 INFO    ASYNCNET (Main): Login success.\n"
                "2026-10-18 10:00:02.000 ERROR   APP (Main): boom\n")
    node.write(DCS_OLD, dcs_line(0))
    node.write(DCS_COPY, dcs_line(1))
    node.write(SECRET, "TOP-SECRET-CONTENT")
    return node


def server_setup(node: FakeNode | None = None, *, instance_locals: dict | None = None):
    node = node or dcs_log_files()
    server = ServerDouble("My Server", node, SERVER_HOME, instance_locals=instance_locals)
    app, api, _ = mounted(node=node, servers=[server])
    return app, node, server


# ------------------------------------------------------------------------- 1. the declared rows

def test_the_four_log_rows_are_declared(admin_rows):
    """Each row names its action, its risk class, its empty floor and its MCP exclusion.

    The PERSONAL class supplies both policies: the api-key floor, and ``mcp=False``. The row states
    neither, so a forgotten keyword cannot leave a log open.
    """
    declared = {(row.method, row.path, row.action, row.risk, row.min_auth, row.mcp, row.owner)
                for row in admin_rows if '/logs' in row.path}
    assert declared == {
        ("GET", "/servers/{server_name}/logs", "list_server_logs", Risk.PERSONAL, "", False, "admin"),
        ("GET", "/servers/{server_name}/logs/{file}", "read_server_log", Risk.PERSONAL, "", False, "admin"),
        ("GET", "/nodes/{node_name}/logs", "list_node_logs", Risk.PERSONAL, "", False, "admin"),
        ("GET", "/nodes/{node_name}/logs/{file}", "read_node_log", Risk.PERSONAL, "", False, "admin"),
    }


def test_the_read_rows_take_the_file_as_a_path_segment(admin_rows):
    """``file`` is required (a path segment), every other parameter has a default (a GET row)."""
    import inspect

    for action, path_params in (("read_server_log", {"server_name", "file"}),
                                ("read_node_log", {"node_name", "file"})):
        signature = inspect.signature(actions_module.action_registry()[action])
        parameters = {name: param for name, param in signature.parameters.items() if name != "ctx"}
        assert set(parameters) == path_params | {"contains", "level", "since", "until", "lines",
                                                 "tail", "cursor"}, action
        for name, param in parameters.items():
            if name in path_params:
                assert param.default is inspect.Parameter.empty, f"{action}: {name} must be required"
                continue
            assert param.default is not inspect.Parameter.empty, f"{action}: {name} has no default"


# ---------------------------------------------------------------------------- 2. the server log

@pytest.mark.asyncio
async def test_list_server_logs_answers_200_with_its_files():
    app, node, _ = server_setup()

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/My%20Server/logs", headers={"X-API-Key": API_KEY})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and "code" not in body
    assert body["log"] == "dcs" and body["server_name"] == "My Server" and body["node"] == "node1"
    assert {(file["name"], file["live"]) for file in body["files"]} == {
        ("dcs.log", True), ("dcs.log.old", False), ("dcs-20261018-100500.log", False)}


@pytest.mark.asyncio
async def test_read_server_log_filters_bounds_and_resumes():
    app, node, _ = server_setup()

    async with asgi_client(app) as client:
        filtered = await client.get("/api/v1/servers/My%20Server/logs/dcs.log",
                                   params={"contains": ["asyncnet"], "level": "info"},
                                   headers={"X-API-Key": API_KEY})
        assert filtered.status_code == 200
        body = filtered.json()
        assert body["file"] == "dcs.log"
        assert [line["text"] for line in body["lines"]] == ["ASYNCNET (Main): Login success."]

        bounded = await client.get("/api/v1/servers/My%20Server/logs/dcs.log",
                                  params={"lines": 1}, headers={"X-API-Key": API_KEY})
        bounded_body = bounded.json()
        assert [line["level"] for line in bounded_body["lines"]] == ["ERROR"]
        assert bounded_body["more"] is True
        assert bounded_body["cursor"] and bounded_body["utc"] is True

        # the cursor continues after what was read, and nothing new means no line
        follow = await client.get("/api/v1/servers/My%20Server/logs/dcs.log",
                                  params={"cursor": bounded_body["cursor"]}, headers={"X-API-Key": API_KEY})
        assert follow.status_code == 200
        assert follow.json()["lines"] == []
        node.append(DCS_LOG, "2026-10-18 10:00:03.000 ERROR   APP (Main): late\n")
        later = await client.get("/api/v1/servers/My%20Server/logs/dcs.log",
                                 params={"cursor": bounded_body["cursor"]}, headers={"X-API-Key": API_KEY})
        assert [line["text"] for line in later.json()["lines"]] == ["APP (Main): late"]


@pytest.mark.asyncio
async def test_read_a_rotated_server_log_by_name():
    app, _, _ = server_setup()

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/My%20Server/logs/dcs.log.old",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200
    assert [line["text"] for line in response.json()["lines"]] == ["APP (Main): event 0"]


@pytest.mark.asyncio
async def test_a_configured_log_path_wins_over_the_default(tmp_path):
    """The LogAnalyser ``log`` setting of the instance decides the directory and the live name."""
    node = FakeNode()
    node.write("elsewhere/dcs2.log", dcs_line(7))
    server = ServerDouble("My Server", node, SERVER_HOME,
                          instance_locals={"extensions": {"LogAnalyser": {"log": "elsewhere/dcs2.log"}}})
    app, _, _ = mounted(node=node, servers=[server])

    async with asgi_client(app) as client:
        listing = await client.get("/api/v1/servers/My%20Server/logs", headers={"X-API-Key": API_KEY})
        read = await client.get("/api/v1/servers/My%20Server/logs/dcs2.log",
                                headers={"X-API-Key": API_KEY})

    assert listing.status_code == 200
    assert [(file["name"], file["live"]) for file in listing.json()["files"]] == [("dcs2.log", True)]
    assert [line["text"] for line in read.json()["lines"]] == ["APP (Main): event 7"]


@pytest.mark.asyncio
async def test_lines_is_clamped_to_the_readers_maximum():
    """``lines=`` beyond the reader's ceiling is clamped, so a request cannot ask for everything."""
    node = FakeNode()
    node.write(BOT_LOG, "".join(bot_line(i) for i in range(2100)))
    app, _, _ = mounted(node=node)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/nodes/node1/logs/dcssb-node1.log",
                                    params={"lines": 5000}, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200
    assert len(response.json()["lines"]) == 2000


# ------------------------------------------------------------------------------ 3. the node log

@pytest.mark.asyncio
async def test_list_node_logs_answers_200_with_its_files():
    node = bot_log_only()
    app, _, _ = mounted(node=node)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/nodes/node1/logs", headers={"X-API-Key": API_KEY})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok" and "code" not in body
    assert body["log"] == "bot" and body["node"] == "node1"
    assert {(file["name"], file["live"]) for file in body["files"]} == {
        ("dcssb-node1.log", True), ("dcssb-node1.log.1", False)}


@pytest.mark.asyncio
async def test_read_node_log_keeps_a_traceback_with_its_entry():
    node = bot_log_only()
    app, _, _ = mounted(node=node)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/nodes/node1/logs/dcssb-node1.log",
                                    params={"level": "error"}, headers={"X-API-Key": API_KEY})

    assert response.status_code == 200
    lines = response.json()["lines"]
    assert [(line["level"], line["text"]) for line in lines] == [
        ("ERROR", "message 2\nTraceback (most recent call last):\n  File \"x.py\", line 1\nValueError: boom")]


@pytest.mark.asyncio
async def test_read_a_rotated_node_log_by_name():
    node = bot_log_only()
    app, _, _ = mounted(node=node)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/nodes/node1/logs/dcssb-node1.log.1",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == 200
    assert [line["text"] for line in response.json()["lines"]] == ["message 0"]


@pytest.mark.asyncio
async def test_the_node_log_utc_flag_follows_the_nodes_own_logging_config():
    """``logging.utc: false`` makes the node's stamps local time, and the answer says which it is."""
    node = bot_log_only()
    node.config = {"logging": {"utc": False}}
    app, _, _ = mounted(node=node)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/nodes/node1/logs/dcssb-node1.log",
                                    headers={"X-API-Key": API_KEY})

    assert response.json()["utc"] is False


# ------------------------------------------------------------------------- 4. the credential floor

@pytest.mark.asyncio
async def test_no_credential_is_401_on_every_row():
    """The PERSONAL class floors every row, even where the legacy default leaves loopback open."""
    node = dcs_log_files()
    for path in (BOT_OLD, BOT_LOG):
        node.write(path, bot_line(1))
    app, _, _ = mounted(node=node, servers=[ServerDouble("My Server", node, SERVER_HOME)])

    async with asgi_client(app) as client:
        paths = ("/api/v1/servers/My%20Server/logs",
                 "/api/v1/servers/My%20Server/logs/dcs.log",
                 "/api/v1/nodes/node1/logs",
                 "/api/v1/nodes/node1/logs/dcssb-node1.log")
        answers = [(path, await client.get(path)) for path in paths]
        allowed = [(path, await client.get(path, headers={"X-API-Key": API_KEY})) for path in paths]

    assert [response.status_code for _, response in answers] == [401, 401, 401, 401]
    assert all(response.headers["www-authenticate"] == "Bearer" for _, response in answers)
    assert [response.status_code for _, response in allowed] == [200, 200, 200, 200]


# --------------------------------------------------------- 5. a name the listing does not carry

#: The status a NOT-FOUND refusal carries through the v1 mount: the action states
#: ``code=NOT_FOUND``, which ``core.action_surface.status_for`` maps to 404. What the surface
#: guarantees here is the refusal itself and that it costs NO read — asserted below.
REFUSAL_STATUS = 404

#: The status a refusal that carries NO code keeps: a domain refusal is a 400, and a transport maps
#: it there. The two cases below are the action's own verdict, not an absence.
DOMAIN_REFUSAL_STATUS = 400


@pytest.mark.parametrize("name", ["secret.txt", "dcs.log.old.bak", "other.log"])
@pytest.mark.asyncio
async def test_a_name_outside_the_listing_is_refused_and_reads_nothing(name):
    app, node, _ = server_setup()
    node.reads.clear()
    node.listings.clear()

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/servers/My%20Server/logs/{name}",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == REFUSAL_STATUS
    body = response.json()
    assert body["status"] == "error"
    assert body["code"] == "not_found"
    assert "No log file" in body["message"]
    assert node.reads == [], f"the refusal read {node.reads}"
    assert node.listings, "the name must have been matched against a fresh listing"


@pytest.mark.parametrize("segment", ["..%2Fsecret.txt", "%2e%2e%5Csecret.txt", "%2Fetc%2Fpasswd",
                                    "C%3A%5CWindows%5Cwin.ini", "logs%2Fother.log",
                                    "..%2F..%2Fmain.yaml"])
@pytest.mark.asyncio
async def test_a_path_is_never_accepted_as_a_file(segment):
    """A path is refused by the route or by the listing match — never opened, wherever it is cut."""
    app, node, _ = server_setup()
    node.reads.clear()

    async with asgi_client(app) as client:
        response = await client.get(f"/api/v1/servers/My%20Server/logs/{segment}",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code != 200, segment
    assert "TOP-SECRET-CONTENT" not in response.text
    assert node.reads == [], f"the refusal read {node.reads}"


@pytest.mark.asyncio
async def test_a_node_log_name_outside_the_listing_is_refused_and_reads_nothing():
    node = bot_log_only()
    app, _, _ = mounted(node=node)
    node.reads.clear()

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/nodes/node1/logs/logs%2Fother.log",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code in (400, 404)
    assert node.reads == []


# ------------------------------------------------------------------------------ 6. the actors

@pytest.mark.asyncio
async def test_an_unknown_server_is_the_mounts_404_before_any_action_runs():
    app, node, _ = server_setup()

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/servers/nope/logs", headers={"X-API-Key": API_KEY})

    assert response.status_code == 404
    body = response.json()
    assert body["status"] == "error" and body["code"] == "not_found"
    assert node.listings == [] and node.reads == []


@pytest.mark.asyncio
async def test_an_unknown_node_is_a_typed_refusal():
    app, _, node = mounted(node=bot_log_only())
    node.reads.clear()

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/nodes/nowhere/logs", headers={"X-API-Key": API_KEY})

    assert response.status_code == REFUSAL_STATUS
    body = response.json()
    assert body["message"] == "Node 'nowhere' is offline or unknown."
    assert body["code"] == "not_found", "an unknown node is an absence, not a domain refusal"
    assert node.reads == []


@pytest.mark.asyncio
async def test_an_unreadable_log_file_is_a_refusal_naming_it():
    node = bot_log_only()
    node.unreadable.add(BOT_LOG)
    app, _, _ = mounted(node=node)

    async with asgi_client(app) as client:
        response = await client.get("/api/v1/nodes/node1/logs/dcssb-node1.log",
                                    headers={"X-API-Key": API_KEY})

    assert response.status_code == DOMAIN_REFUSAL_STATUS
    assert "cannot be read" in response.json()["message"]


# ------------------------------------------------------- 7. the actions themselves, without HTTP

@pytest.mark.asyncio
async def test_the_actions_are_reachable_without_a_transport(admin_rows):
    """A direct call drives the same body: the ctx is a plain ActionContext over the doubles."""
    node = bot_log_only()
    ctx = ActionContext(node=cast(Any, node), bus=cast(
        Any, types.SimpleNamespace(servers={}, node=types.SimpleNamespace(all_nodes={}))))
    ctx._scope = types.SimpleNamespace(unrestricted=True, resolved=True, allows=lambda *_: True)

    listing = await actions_module.action_registry()["list_node_logs"](ctx, "node1")
    assert listing.success is True and listing.log == "bot"
    assert [file["name"] for file in listing.files] == ["dcssb-node1.log", "dcssb-node1.log.1"]

    read = await actions_module.action_registry()["read_node_log"](ctx, "node1", "dcssb-node1.log",
                                                                   level="debug", lines=10)
    assert read.success is True
    assert [line["text"] for line in read.lines] == ["message 1", "message 2\nTraceback (most recent "
                                                     "call last):\n  File \"x.py\", line 1\n"
                                                     "ValueError: boom", "message 3"]
    assert read.cursor and read.utc is True

    missing = await actions_module.action_registry()["read_node_log"](ctx, "node1", "other.log")
    assert missing.success is False and "No log file" in missing.message
    assert missing.code == "not_found"
