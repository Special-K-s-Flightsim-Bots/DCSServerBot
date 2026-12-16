"""``debug: true`` prints ONE access line per request, saying whether its address was forwarded.

THE DEFECT THIS PINS. The line used to print ``<claimed> via <socket peer>`` and claimed the second
field was "the socket peer, never a header: a caller cannot rename itself here". That premise fails
in exactly the deployment the line exists for: uvicorn's ``ProxyHeadersMiddleware`` is on by
default, and when a request arrives from a trusted proxy it REPLACES ``scope["client"]`` with the
forwarded address before this code runs. Behind Cloudflare both fields then printed the same
VISITOR address while reading as a proxy hop, so an operator who blocked that prefix at the firewall
blocked nothing.

WHAT IS PINNED, through the real ``WebService`` built from a real ``webservice.yaml``:

* with ``debug: true`` one request produces EXACTLY one line carrying the address the server
  reports, a ``[proxied]``/``[direct]`` marker, the method, the path, the status and the
  User-Agent — never the query string;
* the marker is ``[proxied]`` for a request carrying ``CF-Connecting-IP`` or ``X-Forwarded-For``,
  and for the shape a trusted proxy's rewrite leaves behind — reported client equal to the claimed
  value;
* the marker is ``[direct]`` for a request carrying neither header;
* the address printed is ``request.client.host``, the SAME value the busy refusal names, and a
  forwarding header does not rename it;
* the User-Agent is one sanitised line, cut to the sanitiser's own limit;
* with ``debug`` off NO line is logged and no middleware is installed (the control);
* a request the ACCESS GATE refuses still produces its line: the log runs outside the gate;
* the uvicorn config is left at its own defaults — ``proxy_headers``/``forwarded_allow_ips`` are
  never touched, so no policy starts believing the claimed header.
"""
from __future__ import annotations

import logging
import os
import re

import httpx
import pytest
from fastapi import Depends
from starlette.requests import Request

from services.webservice.service import DIRECT, PROXIED
from services.webservice.site_pages import REQUESTER_MAX, requester
from test_webui_frontend_switch import boot  # noqa: F401 - harness: real WebService from disk

#: the address every probe arrives from — a REMOTE address, never loopback.
VISITOR = ("203.0.113.7", 40000)

#: the claimed client a probe puts in ``CF-Connecting-IP``.
CLAIMED = "198.51.100.9"

#: the line's shape. The address, the marker and the quoted target are single fields; the target
#: may hold spaces (a decoded path can), so it is delimited by the quotes instead.
LINE = re.compile(
    r'^WebService: (?P<address>[^ ]+) (?P<marker>\[(?:proxied|direct)\]) '
    r'"(?P<method>[A-Z]+) (?P<target>[^"]*)" -> (?P<status>\d{3}) (?P<ms>\d+)ms '
    r'ua="(?P<ua>[^"]*)"$')

#: the probe's User-Agent. Plain printable text, so the exact field value is predictable.
AGENT = "Mozilla/5.0 (probe; +https://example.invalid)"


@pytest.fixture(autouse=True)
def _bot_argv(monkeypatch):
    """The schema validator's ``unique_port`` reads ``COMMAND_LINE_ARGS.node`` (see the harness)."""
    import types

    import core.commandline as commandline
    monkeypatch.setattr(commandline, "COMMAND_LINE_ARGS",
                        types.SimpleNamespace(node="master", config="config"))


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


def _access_lines(caplog) -> list[str]:
    """The access lines this process logged: the ones this middleware writes, never the boot warning."""
    return [record.getMessage() for record in caplog.records
            if record.name.startswith("services.webservice")
            and record.getMessage().startswith("WebService: ")
            and " ua=" in record.getMessage()]


def _parse(caplog) -> re.Match:
    lines = _access_lines(caplog)
    assert len(lines) == 1, f"one request must print exactly one access line: {lines}"
    match = LINE.match(lines[0])
    assert match is not None, f"the access line's shape changed: {lines[0]!r}"
    return match


def _debug_service(config_dir):
    """The real service with ``debug: true`` and no shell: the gate and the middleware, nothing else."""
    return boot(config_dir, "  debug: true", frontend="false")


# ------------------------------------------------------------------- one line, naming the caller

@pytest.mark.asyncio
async def test_one_request_prints_one_line_naming_the_caller(tmp_path, caplog):
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                            "User-Agent": AGENT}) as http:
            response = await http.get(f"{path}?a=1&b=2")

    assert response.status_code == 200, response.text
    match = _parse(caplog)
    assert match["address"] == VISITOR[0], \
        f"the line names the address the server reports: {match['address']!r}"
    assert match["marker"] == PROXIED
    assert match["method"] == "GET"
    assert match["target"] == "/probe", \
        f"the access line must carry the path only, not the query string: {match['target']!r}"
    assert "a=1" not in match["target"] and "b=2" not in match["target"]
    assert match["status"] == "200"
    assert match["ua"] == AGENT
    assert 0 <= int(match["ms"]) < 5000, f"the wall time is not a duration: {match['ms']}"


@pytest.mark.asyncio
async def test_cf_connecting_ip_marks_a_forwarded_address(tmp_path, caplog):
    """The pinned Cloudflare shape: the header is present, so the address printed is a forwarded one."""
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                            "User-Agent": AGENT}) as http:
            assert (await http.get(path)).status_code == 200

    assert _parse(caplog)["marker"] == PROXIED


@pytest.mark.asyncio
async def test_forwarded_for_alone_marks_a_forwarded_address_without_renaming_it(tmp_path, caplog):
    """``X-Forwarded-For`` marks the line; the address printed stays ``request.client.host``."""
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"X-Forwarded-For": "192.0.2.5, 192.0.2.6",
                                            "User-Agent": AGENT}) as http:
            response = await http.get(path)

    match = _parse(caplog)
    assert match["marker"] == PROXIED
    assert match["address"] == VISITOR[0], \
        f"a header must not rename the address printed: {match['address']!r}"
    assert response.json()["peer"] == VISITOR[0]


@pytest.mark.asyncio
async def test_no_forwarding_header_marks_a_direct_address(tmp_path, caplog):
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
            assert (await http.get(path)).status_code == 200

    match = _parse(caplog)
    assert match["marker"] == DIRECT
    assert match["address"] == VISITOR[0]


@pytest.mark.asyncio
async def test_a_reported_client_equal_to_the_claimed_value_is_proxied(tmp_path, caplog):
    """The uvicorn-rewrite shape: the proxy replaced ``scope["client"]`` with the forwarded address."""
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)
    rewritten = (CLAIMED, 0)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, peer=rewritten,
                           headers={"CF-Connecting-IP": CLAIMED, "User-Agent": AGENT}) as http:
            response = await http.get(path)

    match = _parse(caplog)
    assert match["marker"] == PROXIED
    assert match["address"] == CLAIMED, \
        f"the line names the address the server reports: {match['address']!r}"
    assert response.json()["peer"] == CLAIMED, "request.client.host changed inside the handler"


@pytest.mark.asyncio
async def test_the_line_and_the_busy_refusal_name_the_same_address(tmp_path, caplog):
    """No divergence: the line's address is the one the busy refusal prints for the same request."""
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                            "User-Agent": AGENT}) as http:
            response = await http.get(path)

    match = _parse(caplog)
    asked_by = response.json()["requester"]
    assert asked_by.split(" ")[0] == match["address"], \
        f"the line and the busy refusal disagree: {match['address']!r} vs {asked_by!r}"
    assert asked_by.endswith(f'"{AGENT}"'), f"busy refusal shape changed: {asked_by!r}"


# ------------------------------------------------------------------------------- the sanitised UA

@pytest.mark.asyncio
async def test_a_hostile_agent_is_one_truncated_printable_line(tmp_path, caplog):
    """A UA carrying CRLF or a wall of text cannot forge a log line or flood it."""
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)
    agent = 'Mozilla/5.0\r\nWARNING forged line\r\n\t"quoted"' + "A" * 400 + "\r\n"

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"User-Agent": agent}) as http:
            assert (await http.get(path)).status_code == 200

    match = _parse(caplog)
    line = match.group(0)
    assert "\n" not in line and "\r" not in line, f"the access line broke: {line!r}"
    assert len(match["ua"]) <= REQUESTER_MAX, f"the UA was not cut to {REQUESTER_MAX}: {len(match['ua'])}"
    assert match["ua"].startswith("Mozilla/5.0 WARNING forged line"), \
        f"the UA's own text was dropped, not sanitised: {match['ua']!r}"
    assert "AAAA" in match["ua"], "the UA was emptied instead of truncated"
    assert all(" " <= char <= "~" for char in line), f"a non-printable character survived: {line!r}"


# ------------------------------------------------------------------------ debug off: no line, no mw

def middleware_names(app) -> list[str]:
    return [middleware.cls.__name__ for middleware in app.user_middleware]


@pytest.mark.asyncio
async def test_debug_off_installs_no_middleware_and_logs_no_line(tmp_path, caplog):
    """The control: without ``debug`` the switch does nothing at all, and no request is printed."""
    svc = boot(tmp_path, "", frontend="false")
    path = _probe(svc.app)

    assert middleware_names(svc.app) == [], \
        f"debug off must install no middleware: {middleware_names(svc.app)}"

    with caplog.at_level(logging.DEBUG):
        async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                            "User-Agent": AGENT}) as http:
            assert (await http.get(path)).status_code == 200

    assert _access_lines(caplog) == [], f"debug off logged a request: {_access_lines(caplog)}"


@pytest.mark.asyncio
async def test_debug_on_installs_exactly_one_http_middleware(tmp_path):
    svc = _debug_service(tmp_path)
    assert middleware_names(svc.app) == ["BaseHTTPMiddleware"], middleware_names(svc.app)


# ------------------------------------------------------- the gate refuses: the line is still there

@pytest.mark.asyncio
async def test_a_request_refused_by_the_access_gate_still_produces_its_line(tmp_path, caplog):
    """The log runs OUTSIDE the gate: a refusal is exactly the request worth seeing."""
    svc = _debug_service(tmp_path)
    path = _probe(svc.app, "/undeclared", guarded=False)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                            "User-Agent": AGENT}) as http:
            response = await http.get(path)

    assert response.status_code == 403, response.text
    match = _parse(caplog)
    assert match["status"] == "403"
    assert match["target"] == "/undeclared"
    assert match["marker"] == PROXIED
    assert match["address"] == VISITOR[0]


# ---------------------------------------------------------- the uvicorn config is left untouched

def test_the_uvicorn_config_keeps_its_own_proxy_settings(tmp_path):
    """Nothing here may make a policy believe a header: the config is the one uvicorn defaults to."""
    svc = _debug_service(tmp_path)
    assert svc.server.config.proxy_headers is True
    assert svc.server.config.forwarded_allow_ips == os.environ.get("FORWARDED_ALLOW_IPS",
                                                                  "127.0.0.1,::1")


# ------------------------------------------------- loopback bind with local: none warns at startup

def _write_restapi_default(tmp_path, level: str) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir(exist_ok=True)
    (plugins / "restapi.yaml").write_text(
        f"DEFAULT:\n  security:\n    default:\n      local: {level}\n", encoding="utf-8")


def _local_none_warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno == logging.WARNING
            and "security.default.local" in record.getMessage()
            and "resolves to 'none'" in record.getMessage()]


def test_a_loopback_bind_with_local_none_warns_at_startup(tmp_path, caplog):
    _write_restapi_default(tmp_path, "none")
    with caplog.at_level(logging.WARNING):
        boot(tmp_path, "", frontend="false")
    warnings = _local_none_warnings(caplog)
    assert len(warnings) == 1, f"expected one startup warning, got {warnings}"
    assert "127.0.0.1" in warnings[0], warnings[0]


def test_a_loopback_bind_with_local_api_key_does_not_warn(tmp_path, caplog):
    _write_restapi_default(tmp_path, "api_key")
    with caplog.at_level(logging.WARNING):
        boot(tmp_path, "", frontend="false")
    assert _local_none_warnings(caplog) == []


# ---------------------------------------------------- the shipped sample leaves debug off

def test_the_sample_webservice_config_sets_debug_false():
    """The sample must not ship ``debug: true``: it would expose /docs, /redoc and /openapi.json."""
    import yaml

    sample = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "samples", "services", "webservice.yaml")
    with open(sample, encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    assert config["DEFAULT"]["debug"] is False, \
        f"the sample webservice.yaml must set debug: false, got {config['DEFAULT'].get('debug')!r}"
