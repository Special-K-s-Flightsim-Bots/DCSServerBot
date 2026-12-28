"""The webservice's own log files: ``logs/access.log`` (one line per request) and
``logs/faillog.log`` (one line per refused credential attempt).

Both files are owned by :mod:`services.webservice.logs`; their loggers never propagate, so a
line can never reach the bot's main log (``logs/dcssb-<node>.log``) or the console.

WHAT IS PINNED, through the real ``WebService`` built from a real ``webservice.yaml``:

* ``access_log`` defaults to on: one request produces EXACTLY one line in ``logs/access.log``
  carrying the address the server reports, a ``[proxied]``/``[direct]`` marker, the method, the
  target, the status, the ms and the User-Agent — and no access line reaches the main logger;
* ``access_log: {enabled: false}`` installs NO middleware and writes nothing;
* ``debug: true`` keeps the docs endpoints and logs no request (with the access log on or off);
* the marker is ``[proxied]`` for a request carrying ``CF-Connecting-IP`` or ``X-Forwarded-For``,
  and for the shape a trusted proxy's rewrite leaves behind — reported client equal to claimed;
* the User-Agent stays one sanitised line, cut to the sanitiser's own limit;
* sensitive query-parameter values are redacted in the access line;
* a request the ACCESS GATE refuses still produces its line: the log runs outside the gate;
* ``fail_log`` defaults to on: a wrong-password sign-in writes ONE line to ``logs/faillog.log``
  (username, reason, attempts left — never the password), a successful sign-in none, and an API
  request only when it PRESENTED a credential that was not accepted;
* the handlers reuse the bot's own rotation / UTC settings and are attached idempotently and
  closed in ``stop()``;
* per-file rotation overrides: ``logrotate_size`` / ``logrotate_count`` in each block apply to its
  own handler, absent keys inherit ``main.yaml`` ``logging`` and fall back to 10485760 / 5;
* the schema declares both blocks with ``enabled`` default true and nullable rotation keys; the
  sample carries the block form.
"""
from __future__ import annotations

import logging
import os
import re
import time

import httpx
import pytest
from fastapi import Depends
from starlette.requests import Request

from services.webservice import logs
from services.webservice.auth import local as local_auth
from services.webservice.service import DIRECT, PROXIED
from services.webservice.site_pages import REQUESTER_MAX, requester
from test_webui_frontend_switch import boot, middleware_names, node_for, service_config

#: the address every probe arrives from — a REMOTE address, never loopback.
VISITOR = ("203.0.113.7", 40000)

#: the claimed client a probe puts in ``CF-Connecting-IP``.
CLAIMED = "198.51.100.9"

#: the access line's shape (the message field only; the file prefixes timestamp and level).
LINE = re.compile(
    r'^(?P<address>[^ ]+) (?P<marker>\[(?:proxied|direct)\]) '
    r'"(?P<method>[A-Z]+) (?P<target>[^"]*)" -> (?P<status>\d{3}) (?P<ms>\d+)ms '
    r'ua="(?P<ua>[^"]*)"$')

#: the prefix a file line carries: UTC (or local) timestamp with ms, space, level, tab.
FILE_PREFIX = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} (?:INFO|WARNING|ERROR)\t')

#: the probe's User-Agent. Plain printable text, so the exact field value is predictable.
AGENT = "Mozilla/5.0 (probe; +https://example.invalid)"

PASSWORD = "correct horse battery staple"
WRONG_PASSWORD = "wrong-password-9c1f"
BOT_YAML = "roles:\n  Admin:\n    - specialk\n"
API_KEY = "the-real-api-key"
WRONG_KEY = "not-the-key-7f2a"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA_PATH = os.path.join(REPO_ROOT, "services", "webservice", "schemas", "webservice_schema.yaml")
SAMPLE_PATH = os.path.join(REPO_ROOT, "samples", "services", "webservice.yaml")


@pytest.fixture(autouse=True)
def _bot_argv(monkeypatch):
    """The schema validator's ``unique_port`` reads ``COMMAND_LINE_ARGS.node`` (see the harness)."""
    import types

    import core.commandline as commandline
    monkeypatch.setattr(commandline, "COMMAND_LINE_ARGS",
                        types.SimpleNamespace(node="master", config="config"))


@pytest.fixture(autouse=True)
def _closed_log_handlers():
    """Detach the two file handlers around every test, so no test writes into another's tmp dir."""
    logs.close()
    yield
    logs.close()


def _own_guard() -> bool:
    """A route-level guard of the route's own: the access gate allows such a route undeclared."""
    return True


def _probe(app, path: str = "/probe", *, guarded: bool = True) -> str:
    """Register one GET route, and return its path.

    ``guarded`` gives the route its own dependency, which the gate recognises as the legacy,
    self-guarded surface and allows; without it the gate refuses the route (deny by default).
    The handler answers the address it sees plus :func:`requester`, the one the busy refusal
    prints, so both can be compared with the line.
    """
    async def handler(request: Request) -> dict:
        return {"peer": getattr(request.client, "host", None), "requester": requester(request)}

    if guarded:
        app.add_api_route(path, handler, methods=["GET"], dependencies=[Depends(_own_guard)])
    else:
        app.add_api_route(path, handler, methods=["GET"])
    return path


def _client(app, *, peer=VISITOR, headers: dict | None = None):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=peer),
                             base_url="https://public.example", headers=headers or {})


def _file_messages(path) -> list[str]:
    """The message field of every line of *path* (``[]`` when the file does not exist)."""
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    messages = []
    for line in lines:
        assert FILE_PREFIX.match(line), f"the log line does not carry the main-log shape: {line!r}"
        messages.append(line.split("\t", 1)[1])
    return messages


def _access_messages(tmp_path) -> list[str]:
    return _file_messages(tmp_path / logs.ACCESS_PATH)


def _fail_messages(tmp_path) -> list[str]:
    return _file_messages(tmp_path / logs.FAIL_PATH)


def _parse(tmp_path) -> re.Match:
    lines = _access_messages(tmp_path)
    assert len(lines) == 1, f"one request must write exactly one access line: {lines}"
    match = LINE.match(lines[0])
    assert match is not None, f"the access line's shape changed: {lines[0]!r}"
    return match


def _main_log_messages(caplog) -> list[str]:
    """Every log line of THIS process except httpx's transcript and the two webservice files."""
    return [record.getMessage() for record in caplog.records
            if not record.name.startswith(("httpx", "httpcore"))
            and record.name not in (logs.ACCESS_LOGGER, logs.FAIL_LOGGER)]


def _access_shaped(lines: list[str]) -> list[str]:
    """The lines that look like an access line (method target -> status ms ua=)."""
    return [line for line in lines if " -> " in line and " ua=" in line]


# ------------------------------------------------------------------- one line, naming the caller

@pytest.mark.asyncio
async def test_access_log_default_writes_one_line_and_never_the_main_log(tmp_path, monkeypatch,
                                                                          caplog):
    """The key absent means on: one request writes one line to ``logs/access.log``, nothing else."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)

    with caplog.at_level(logging.DEBUG):
        async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                             "User-Agent": AGENT}) as http:
            response = await http.get(f"{path}?a=1&b=2")

    assert response.status_code == 200, response.text
    match = _parse(tmp_path)
    assert match["address"] == VISITOR[0], \
        f"the line names the address the server reports: {match['address']!r}"
    assert match["marker"] == PROXIED
    assert match["method"] == "GET"
    assert match["target"] == "/probe?a=1&b=2", \
        f"the access line carries the method target: {match['target']!r}"
    assert match["status"] == "200"
    assert match["ua"] == AGENT
    assert 0 <= int(match["ms"]) < 5000, f"the wall time is not a duration: {match['ms']}"
    assert _access_shaped(_main_log_messages(caplog)) == [], \
        f"the access line reached the main log: {_main_log_messages(caplog)}"


@pytest.mark.asyncio
async def test_cf_connecting_ip_marks_a_forwarded_address(tmp_path, monkeypatch):
    """The pinned Cloudflare shape: the header is present, so the address printed is a forwarded one."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)

    async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                         "User-Agent": AGENT}) as http:
        assert (await http.get(path)).status_code == 200

    assert _parse(tmp_path)["marker"] == PROXIED


@pytest.mark.asyncio
async def test_forwarded_for_alone_marks_a_forwarded_address_without_renaming_it(tmp_path,
                                                                                  monkeypatch):
    """``X-Forwarded-For`` marks the line; the address printed stays ``request.client.host``."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)

    async with _client(svc.app, headers={"X-Forwarded-For": "192.0.2.5, 192.0.2.6",
                                         "User-Agent": AGENT}) as http:
        response = await http.get(path)

    match = _parse(tmp_path)
    assert match["marker"] == PROXIED
    assert match["address"] == VISITOR[0], \
        f"a header must not rename the address printed: {match['address']!r}"
    assert response.json()["peer"] == VISITOR[0]


@pytest.mark.asyncio
async def test_no_forwarding_header_marks_a_direct_address(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)

    async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
        assert (await http.get(path)).status_code == 200

    match = _parse(tmp_path)
    assert match["marker"] == DIRECT
    assert match["address"] == VISITOR[0]


@pytest.mark.asyncio
async def test_a_reported_client_equal_to_the_claimed_value_is_proxied(tmp_path, monkeypatch):
    """The uvicorn-rewrite shape: the proxy replaced ``scope["client"]`` with the forwarded address."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)
    rewritten = (CLAIMED, 0)

    async with _client(svc.app, peer=rewritten,
                       headers={"CF-Connecting-IP": CLAIMED, "User-Agent": AGENT}) as http:
        response = await http.get(path)

    match = _parse(tmp_path)
    assert match["marker"] == PROXIED
    assert match["address"] == CLAIMED, \
        f"the line names the address the server reports: {match['address']!r}"
    assert response.json()["peer"] == CLAIMED, "request.client.host changed inside the handler"


@pytest.mark.asyncio
async def test_the_line_and_the_busy_refusal_name_the_same_address(tmp_path, monkeypatch):
    """No divergence: the line's address is the one the busy refusal prints for the same request."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)

    async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                         "User-Agent": AGENT}) as http:
        response = await http.get(path)

    match = _parse(tmp_path)
    asked_by = response.json()["requester"]
    assert asked_by.split(" ")[0] == match["address"], \
        f"the line and the busy refusal disagree: {match['address']!r} vs {asked_by!r}"
    assert asked_by.endswith(f'"{AGENT}"'), f"busy refusal shape changed: {asked_by!r}"


# ------------------------------------------------------------------------------- the sanitised UA

@pytest.mark.asyncio
async def test_a_hostile_agent_is_one_truncated_printable_line(tmp_path, monkeypatch):
    """A UA carrying CRLF or a wall of text cannot forge a log line or flood it."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)
    agent = 'Mozilla/5.0\r\nWARNING forged line\r\n\t"quoted"' + "A" * 400 + "\r\n"

    async with _client(svc.app, headers={"User-Agent": agent}) as http:
        assert (await http.get(path)).status_code == 200

    match = _parse(tmp_path)
    line = match.group(0)
    assert "\n" not in line and "\r" not in line, f"the access line broke: {line!r}"
    assert len(match["ua"]) <= REQUESTER_MAX, f"the UA was not cut to {REQUESTER_MAX}: {len(match['ua'])}"
    assert match["ua"].startswith("Mozilla/5.0 WARNING forged line"), \
        f"the UA's own text was dropped, not sanitised: {match['ua']!r}"
    assert "AAAA" in match["ua"], "the UA was emptied instead of truncated"
    assert all(" " <= char <= "~" for char in line), f"a non-printable character survived: {line!r}"


# --------------------------------------------------------------------- access_log off: no line, no mw

@pytest.mark.asyncio
async def test_access_log_false_installs_no_middleware_and_logs_nothing(tmp_path, monkeypatch,
                                                                        caplog):
    """The control: ``access_log.enabled: false`` installs no request middleware and writes no line."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "  access_log:\n    enabled: false", frontend="false")
    path = _probe(svc.app)

    assert middleware_names(svc.app) == [], \
        f"access_log off must install no middleware: {middleware_names(svc.app)}"

    with caplog.at_level(logging.DEBUG):
        async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                             "User-Agent": AGENT}) as http:
            assert (await http.get(path)).status_code == 200

    assert not (tmp_path / logs.ACCESS_PATH).exists(), "access_log off opened the access file"
    assert _access_shaped(_main_log_messages(caplog)) == [], \
        f"access_log off logged a request: {_main_log_messages(caplog)}"


@pytest.mark.asyncio
async def test_access_log_default_installs_exactly_one_http_middleware(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    assert middleware_names(svc.app) == ["BaseHTTPMiddleware"], middleware_names(svc.app)


# ------------------------------------------------------------- debug: docs only, never a log line

@pytest.mark.asyncio
async def test_debug_true_keeps_the_docs_endpoints_and_logs_no_request_to_the_main_log(
        tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "  debug: true", frontend="false")
    paths = {getattr(route, "path", "") for route in svc.app.routes}
    assert {"/openapi.json", "/docs", "/redoc"} <= paths, sorted(paths)
    path = _probe(svc.app)

    with caplog.at_level(logging.DEBUG):
        async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
            assert (await http.get(path)).status_code == 200

    assert len(_access_messages(tmp_path)) == 1, \
        f"debug on still writes the access line: {_access_messages(tmp_path)}"
    assert _access_shaped(_main_log_messages(caplog)) == [], \
        f"debug on wrote a request line to the main log: {_main_log_messages(caplog)}"


@pytest.mark.asyncio
async def test_debug_true_with_access_log_off_keeps_the_docs_and_logs_nothing(tmp_path, monkeypatch,
                                                                             caplog):
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "  debug: true\n  access_log:\n    enabled: false", frontend="false")
    paths = {getattr(route, "path", "") for route in svc.app.routes}
    assert {"/openapi.json", "/docs", "/redoc"} <= paths, sorted(paths)
    assert middleware_names(svc.app) == []
    path = _probe(svc.app)

    with caplog.at_level(logging.DEBUG):
        async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
            assert (await http.get(path)).status_code == 200

    assert not (tmp_path / logs.ACCESS_PATH).exists()
    assert _access_shaped(_main_log_messages(caplog)) == []


# ------------------------------------------------------- the gate refuses: the line is still there

@pytest.mark.asyncio
async def test_a_request_refused_by_the_access_gate_still_produces_its_line(tmp_path, monkeypatch):
    """The log runs OUTSIDE the gate: a refusal is exactly the request worth seeing."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app, "/undeclared", guarded=False)

    async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                         "User-Agent": AGENT}) as http:
        response = await http.get(path)

    assert response.status_code == 403, response.text
    match = _parse(tmp_path)
    assert match["status"] == "403"
    assert match["target"] == "/undeclared"
    assert match["marker"] == PROXIED
    assert match["address"] == VISITOR[0]


# ------------------------------------------------------------------ query-string redaction

def test_every_listed_parameter_name_is_redacted_case_insensitively():
    """The card's list is exhaustive: each value becomes ``***``, the name and order stay."""
    for name in ("code", "state", "token", "access_token", "id_token", "refresh_token", "key",
                 "api_key", "apikey", "secret", "password", "session", "sig", "signature"):
        assert logs.redact_query(f"{name}=value") == f"{name}=***", name
    for name in ("Code", "STATE", "Access_Token", "API_KEY"):
        assert logs.redact_query(f"{name}=value") == f"{name}=***", name
    assert logs.redact_query("a=1&b=2") == "a=1&b=2"
    assert logs.redact_query("code=abc&a=1&state=xyz") == "code=***&a=1&state=***"
    assert logs.redact_query("") == ""


def test_a_semicolon_separated_sensitive_parameter_is_redacted():
    """``;`` inside a value never leaks its tail: a sensitive name redacts the rest of the chunk."""
    assert logs.redact_query("x=1;code=SECRET") == "x=1;code=***"
    assert logs.redact_query("code=SECRET;x=1") == "code=***"
    assert logs.redact_query("a=1;code=SECRET&state=xyz") == "a=1;code=***&state=***"


def test_a_semicolon_in_a_value_does_not_leak_its_tail():
    """``;`` is legal inside a value and Starlette splits only on ``&``: the whole value is hidden."""
    assert logs.redact_query("code=A;B") == "code=***"
    assert logs.redact_query("x=1;code=A;B") == "x=1;code=***"
    assert logs.redact_query("q=a;b") == "q=a;b"


@pytest.mark.asyncio
async def test_a_semicolon_separated_parameter_is_redacted_in_the_access_line(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)

    async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
        assert (await http.get(f"{path}?x=1;code=SECRET")).status_code == 200

    text = (tmp_path / logs.ACCESS_PATH).read_text(encoding="utf-8")
    assert "SECRET" not in text, f"a semicolon value reached the access log: {text!r}"
    assert _parse(tmp_path)["target"] == "/probe?x=1;code=***"


@pytest.mark.asyncio
async def test_a_raising_route_writes_one_500_line_and_the_exception_propagates(tmp_path,
                                                                                 monkeypatch):
    """A route that escapes with an exception still writes its access line (status 500)."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")

    async def boom(request: Request) -> dict:
        raise RuntimeError("boom")

    svc.app.add_api_route("/boom", boom, methods=["GET"], dependencies=[Depends(_own_guard)])

    async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
        with pytest.raises(RuntimeError, match="boom"):
            await http.get("/boom")

    match = _parse(tmp_path)
    assert match["status"] == "500"
    assert match["target"] == "/boom"
    assert match["marker"] == DIRECT
    assert 0 <= int(match["ms"]) < 5000, f"the wall time is not a duration: {match['ms']}"


@pytest.mark.asyncio
async def test_query_parameters_are_redacted_in_the_access_line(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)

    async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
        assert (await http.get(f"{path}?code=abc&a=1&state=xyz")).status_code == 200

    assert _parse(tmp_path)["target"] == "/probe?code=***&a=1&state=***"


@pytest.mark.asyncio
async def test_an_oauth_callback_query_never_reaches_the_access_log(tmp_path, monkeypatch):
    """The OAuth code and state must never be written to disk with the callback request."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app, "/auth/discord/callback")

    async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
        assert (await http.get(f"{path}?code=SECRET&state=SECRET")).status_code == 200

    text = (tmp_path / logs.ACCESS_PATH).read_text(encoding="utf-8")
    assert "SECRET" not in text, f"an OAuth value reached the access log: {text!r}"
    assert _parse(tmp_path)["target"] == "/auth/discord/callback?code=***&state=***"


# ---------------------------------------------------------------------------- fail_log: sharp

def _hash(password: str = PASSWORD) -> str:
    return local_auth.hash_password(password, iterations=local_auth.MIN_ITERATIONS)


def _login_service(tmp_path, monkeypatch, extra: str = ""):
    """A real ``WebService`` with the console shell and the password door open."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "services").mkdir(parents=True, exist_ok=True)
    (tmp_path / "services" / "bot.yaml").write_text(BOT_YAML, encoding="utf-8")
    body = ("  auth:\n"
            "    public_base_url: http://localhost:9876\n"
            "    local:\n"
            "      enabled: true\n"
            "      users:\n"
            "        - username: alice\n"
            f"          password_hash: {_hash()}\n"
            "          roles: [Admin]\n") + extra
    return boot(tmp_path, body, frontend="true")


async def _csrf_token(client) -> str:
    page = await client.get("/auth/login")
    match = re.search(r'name="_csrf_token" value="([^"]*)"', page.text)
    assert match, "the login form must render the CSRF field"
    return match.group(1)


async def _post_login(client, username: str, password: str):
    token = await _csrf_token(client)
    return await client.post("/auth/login",
                             data={"username": username, "password": password,
                                   "_csrf_token": token})


@pytest.mark.asyncio
async def test_a_wrong_password_writes_one_fail_line_and_no_main_log_line(tmp_path, monkeypatch,
                                                                          caplog):
    svc = _login_service(tmp_path, monkeypatch)

    with caplog.at_level(logging.DEBUG):
        async with _client(svc.app) as http:
            response = await _post_login(http, "alice", WRONG_PASSWORD)

    assert response.status_code == 401, response.text
    lines = _fail_messages(tmp_path)
    assert len(lines) == 1, f"a wrong password must write exactly one fail line: {lines}"
    line = lines[0]
    assert line.startswith(f"{VISITOR[0]} {DIRECT} password auth refused"), line
    assert 'user="alice"' in line
    assert 'reason="bad credentials"' in line
    assert "attempts_left=4" in line, f"the attempts left are not named: {line!r}"
    assert WRONG_PASSWORD not in line, "the password reached the fail line"
    main = _main_log_messages(caplog)
    assert line not in main, "the fail line was also written to the main log"
    assert not [m for m in main if "password auth refused" in m], main


@pytest.mark.asyncio
async def test_a_successful_sign_in_writes_no_fail_line(tmp_path, monkeypatch):
    svc = _login_service(tmp_path, monkeypatch)

    async with _client(svc.app) as http:
        response = await _post_login(http, "alice", PASSWORD)

    assert response.status_code == 303, response.text
    assert _fail_messages(tmp_path) == [], _fail_messages(tmp_path)


@pytest.mark.asyncio
async def test_fail_log_false_opens_no_file_and_writes_no_line(tmp_path, monkeypatch):
    svc = _login_service(tmp_path, monkeypatch, extra="  fail_log:\n    enabled: false\n")

    async with _client(svc.app) as http:
        assert (await _post_login(http, "alice", WRONG_PASSWORD)).status_code == 401

    assert not (tmp_path / logs.FAIL_PATH).exists(), "fail_log: false opened the fail file"


def _api_app(svc, *, api_key: str = API_KEY, jwt_key: str | None = None):
    """Mount ONE guarded row on *svc.app*, authenticated by a real ``ApiVerifier``.

    Returns the application.
    """
    from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier, Level

    verifier = ApiVerifier(ApiAuthPolicy(api_key=api_key, jwt_key=jwt_key))

    async def handler():
        return {"ok": True}

    svc.app.add_api_route("/api/v1/servers", handler, methods=["GET"],
                          dependencies=[Depends(verifier.v1_dependency(floor=Level.API_KEY))])
    return svc.app


@pytest.mark.asyncio
async def test_api_refusals_fill_the_fail_log_and_a_missing_credential_does_not(tmp_path,
                                                                                monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    app = _api_app(boot(tmp_path, "", frontend="false"))

    with caplog.at_level(logging.DEBUG):
        async with _client(app) as http:
            # no credential at all: a web crawler must not fill the fail log
            assert (await http.get("/api/v1/servers")).status_code == 401
            assert _fail_messages(tmp_path) == []

            wrong = await http.get("/api/v1/servers", headers={"X-API-Key": WRONG_KEY})
            assert wrong.status_code == 401
            lines = _fail_messages(tmp_path)
            assert len(lines) == 1, lines
            line = lines[0]
            assert line.startswith(f"{VISITOR[0]} {DIRECT} api auth refused"), line
            assert 'reason="invalid api key"' in line
            assert "method=GET" in line and "path=/api/v1/servers" in line
            assert WRONG_KEY not in line, "the rejected key reached the fail line"

            good = await http.get("/api/v1/servers", headers={"X-API-Key": API_KEY})
            assert good.status_code == 200, good.text
            assert len(_fail_messages(tmp_path)) == 1, "the accepted key wrote a fail line"

    main = _main_log_messages(caplog)
    assert not [m for m in main if "api auth refused" in m], main


@pytest.mark.asyncio
async def test_a_rejected_bearer_names_the_kind_and_never_the_token(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    token = "junk-token-9f3a2b"
    app = _api_app(boot(tmp_path, "", frontend="false"), jwt_key="the-shared-key")

    async with _client(app) as http:
        response = await http.get("/api/v1/servers", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    lines = _fail_messages(tmp_path)
    assert len(lines) == 1, lines
    assert 'reason="invalid bearer token"' in lines[0], lines[0]
    assert token not in lines[0], "the token reached the fail line"
    assert token[:4] not in lines[0], "a slice of the token reached the fail line"


# ----------------------------------------------------- handler lifecycle and main.yaml settings

def _file_handlers(name: str) -> list[logging.FileHandler]:
    return [handler for handler in logging.getLogger(name).handlers
            if isinstance(handler, logging.FileHandler)
            and handler.baseFilename != os.devnull]


def test_the_handlers_reuse_the_main_log_rotation_and_utc_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    service_config(tmp_path, "", frontend="false")
    node = node_for(tmp_path)
    node.config = {"validation": "lazy",
                   "logging": {"logrotate_size": 2048, "logrotate_count": 2, "utc": False}}
    from services.webservice.service import WebService
    WebService(node)

    for name, path in ((logs.ACCESS_LOGGER, logs.ACCESS_PATH), (logs.FAIL_LOGGER, logs.FAIL_PATH)):
        handlers = _file_handlers(name)
        assert len(handlers) == 1, f"one file handler per logger, got {handlers}"
        handler = handlers[0]
        assert handler.maxBytes == 2048
        assert handler.backupCount == 2
        assert handler.baseFilename == os.path.abspath(path)
        assert handler.formatter._fmt == logs.LOG_FORMAT
        assert handler.formatter.datefmt == logs.LOG_DATEFMT
        assert handler.formatter.converter is time.localtime, "utc: false must use local time"


def test_a_node_without_a_logging_block_uses_the_bot_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    service_config(tmp_path, "", frontend="false")
    node = node_for(tmp_path)          # its config carries no ``logging`` key at all
    from services.webservice.service import WebService
    WebService(node)

    for name in (logs.ACCESS_LOGGER, logs.FAIL_LOGGER):
        handlers = _file_handlers(name)
        assert len(handlers) == 1, handlers
        assert handlers[0].maxBytes == logs.DEFAULT_ROTATE_SIZE
        assert handlers[0].backupCount == logs.DEFAULT_ROTATE_COUNT
        assert handlers[0].formatter.converter is time.gmtime, "utc defaults to true"


def test_attaching_twice_keeps_one_handler_per_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    boot(tmp_path, "", frontend="false")
    logs.attach(access=True, fail=True)

    for name in (logs.ACCESS_LOGGER, logs.FAIL_LOGGER):
        assert len(_file_handlers(name)) == 1, logging.getLogger(name).handlers


@pytest.mark.asyncio
async def test_stop_closes_both_log_handlers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    assert _file_handlers(logs.ACCESS_LOGGER) and _file_handlers(logs.FAIL_LOGGER)

    svc._in_registry_cascade = True          # the bare stop, without the registry cascade
    await svc.stop()

    for name in (logs.ACCESS_LOGGER, logs.FAIL_LOGGER):
        assert _file_handlers(name) == [], f"{name} kept a file handler after stop()"


def test_a_service_with_no_config_attaches_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "services").mkdir(parents=True, exist_ok=True)
    from services.webservice.service import WebService
    svc = WebService(node_for(tmp_path))      # no webservice.yaml on disk
    assert svc.app is None
    assert _file_handlers(logs.ACCESS_LOGGER) == []
    assert _file_handlers(logs.FAIL_LOGGER) == []


# ---------------------------------------------------------- the uvicorn config is left untouched

def test_the_uvicorn_config_keeps_its_own_proxy_settings(tmp_path, monkeypatch):
    """Nothing here may make a policy believe a header: the config is the one uvicorn defaults to."""
    monkeypatch.chdir(tmp_path)
    svc = boot(tmp_path, "", frontend="false")
    assert svc.server.config.proxy_headers is True
    assert svc.server.config.forwarded_allow_ips == os.environ.get("FORWARDED_ALLOW_IPS",
                                                                  "127.0.0.1,::1")


def test_per_file_rotation_overrides_are_independent(tmp_path, monkeypatch):
    """Each block's ``logrotate_size`` / ``logrotate_count`` sets only its own handler."""
    monkeypatch.chdir(tmp_path)
    service_config(tmp_path,
                   "  access_log:\n    logrotate_size: 4096\n    logrotate_count: 3\n"
                   "  fail_log:\n    logrotate_size: 8192\n    logrotate_count: 7\n",
                   frontend="false")
    node = node_for(tmp_path)
    node.config = {"validation": "lazy",
                   "logging": {"logrotate_size": 2048, "logrotate_count": 2, "utc": False}}
    from services.webservice.service import WebService
    WebService(node)

    access = _file_handlers(logs.ACCESS_LOGGER)
    fail = _file_handlers(logs.FAIL_LOGGER)
    assert len(access) == 1 and len(fail) == 1, (access, fail)
    assert access[0].maxBytes == 4096
    assert access[0].backupCount == 3
    assert fail[0].maxBytes == 8192
    assert fail[0].backupCount == 7
    # utc stays inherited from main.yaml logging; there is no per-file utc key
    assert access[0].formatter.converter is time.localtime
    assert fail[0].formatter.converter is time.localtime


def test_absent_rotation_keys_inherit_main_logging_and_fall_back_to_defaults(tmp_path, monkeypatch):
    """A key absent in a block inherits main.yaml logging; with none stated, 10485760 / 5."""
    monkeypatch.chdir(tmp_path)
    service_config(tmp_path,
                   "  access_log:\n    enabled: true\n"
                   "  fail_log:\n    logrotate_size: 4096\n",
                   frontend="false")
    node = node_for(tmp_path)
    node.config = {"validation": "lazy",
                   "logging": {"logrotate_size": 2048, "logrotate_count": 2}}
    from services.webservice.service import WebService
    WebService(node)

    access = _file_handlers(logs.ACCESS_LOGGER)[0]
    fail = _file_handlers(logs.FAIL_LOGGER)[0]
    assert (access.maxBytes, access.backupCount) == (2048, 2)
    assert (fail.maxBytes, fail.backupCount) == (4096, 2)

    # no main.yaml logging block: the keys stated in a block still apply, absent ones use defaults
    service_config(tmp_path,
                   "  access_log:\n    logrotate_count: 9\n"
                   "  fail_log: {}\n",
                   frontend="false")
    node = node_for(tmp_path)
    WebService(node)
    access = _file_handlers(logs.ACCESS_LOGGER)[0]
    fail = _file_handlers(logs.FAIL_LOGGER)[0]
    assert (access.maxBytes, access.backupCount) == (logs.DEFAULT_ROTATE_SIZE, 9)
    assert (fail.maxBytes, fail.backupCount) == (logs.DEFAULT_ROTATE_SIZE, logs.DEFAULT_ROTATE_COUNT)


# ------------------------------------------------------------ the schema and the sample ship it

def test_the_schema_declares_both_log_blocks_with_nullable_rotation():
    from ruamel.yaml import YAML

    document = YAML(typ="safe").load(
        open(SCHEMA_PATH, encoding="utf-8").read())
    mapping = document["mapping"]["DEFAULT"]["mapping"]
    for key, file_name in (("access_log", "logs/access.log"), ("fail_log", "logs/faillog.log")):
        rule = mapping[key]
        assert rule["type"] == "map", (key, rule)
        assert rule["nullable"] is False, (key, rule)
        assert file_name in rule["desc"], (key, rule["desc"])
        assert "example" in rule, (key, rule)
        fields = rule["mapping"]
        assert fields["enabled"]["type"] == "bool", (key, fields["enabled"])
        assert fields["enabled"]["nullable"] is False, (key, fields["enabled"])
        assert fields["enabled"]["default"] is True, (key, fields["enabled"])
        for rotation in ("logrotate_size", "logrotate_count"):
            assert fields[rotation]["type"] == "int", (key, rotation, fields[rotation])
            assert fields[rotation]["nullable"] is True, (key, rotation, fields[rotation])
            assert "main.yaml" in fields[rotation]["desc"], (key, rotation, fields[rotation]["desc"])
    assert "log one line per request" not in mapping["debug"]["desc"]


def test_the_sample_webservice_config_carries_both_keys_and_debug_false():
    """The sample must not ship ``debug: true`` and must show both log blocks (enabled true)."""
    import yaml

    with open(SAMPLE_PATH, encoding="utf-8") as handle:
        config = yaml.safe_load(handle)["DEFAULT"]
    assert config["debug"] is False, \
        f"the sample webservice.yaml must set debug: false, got {config.get('debug')!r}"
    for key in ("access_log", "fail_log"):
        assert isinstance(config[key], dict), (key, config.get(key))
        assert config[key]["enabled"] is True, (key, config[key])
