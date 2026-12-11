"""``debug: true`` prints ONE access line per request, naming the caller.

THE DEFECT THIS PINS. The switch used to raise ``uvicorn.access`` to DEBUG, which printed nothing:
the service builds its uvicorn ``Config`` with ``log_config=None``, and uvicorn then empties that
logger's handlers and turns its propagation off — a level on a handler-less, non-propagating logger
is silent. So ``debug: true`` served the API docs endpoints and logged no request at all, and the
operator who turned it on to learn who was crawling learned nothing.

WHAT IS PINNED, through the real ``WebService`` built from a real ``webservice.yaml``:

* with ``debug: true`` one request produces EXACTLY one line carrying the method, the path, the
  query, the status, the socket peer, the client the request CLAIMS (``CF-Connecting-IP``) and the
  User-Agent;
* the claimed client falls back to the head of ``X-Forwarded-For``, and is ``-`` with neither;
* the User-Agent is one sanitised line, cut to the sanitiser's own limit;
* with ``debug`` off NO line is logged and no middleware is installed (the control);
* a request the ACCESS GATE refuses still produces its line: the log runs outside the gate;
* the peer in the line is the socket peer, and ``request.client.host`` inside a handler is
  unchanged by the middleware;
* the uvicorn config is left at its own defaults — ``proxy_headers``/``forwarded_allow_ips`` are
  never touched, so no policy starts believing the claimed header.

The busy-refusal WARNING's address is UNEXERCISED here: the middleware only reads
``request.client`` and writes a log record, and the pin above shows the same value reaching a
handler unchanged.
"""
from __future__ import annotations

import logging
import os
import re

import httpx
import pytest
from fastapi import Depends
from starlette.requests import Request

from services.webservice.site_pages import REQUESTER_MAX
from test_webui_frontend_switch import boot  # noqa: F401 - harness: real WebService from disk

#: the socket peer every probe arrives from — a REMOTE address, never loopback.
VISITOR = ("203.0.113.7", 40000)

#: the claimed client a probe puts in ``CF-Connecting-IP``.
CLAIMED = "198.51.100.9"

#: the line's shape. ``claimed`` and ``peer`` are single fields; the target may hold spaces (a
#: decoded path can), so it is delimited by the quotes instead.
LINE = re.compile(
    r'^WebService: (?P<claimed>[^ ]+) via (?P<peer>[^ ]+) '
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
    """
    async def handler(request: Request) -> dict:
        return {"peer": getattr(request.client, "host", None), "claimed": CLAIMED}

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
            and " via " in record.getMessage()]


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
    assert match["claimed"] == CLAIMED
    assert match["peer"] == f"{VISITOR[0]}:{VISITOR[1]}"
    assert match["method"] == "GET"
    assert match["target"] == "/probe?a=1&b=2"
    assert match["status"] == "200"
    assert match["ua"] == AGENT
    assert 0 <= int(match["ms"]) < 5000, f"the wall time is not a duration: {match['ms']}"


@pytest.mark.asyncio
async def test_the_claimed_client_falls_back_to_the_head_of_forwarded_for(tmp_path, caplog):
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"X-Forwarded-For": "192.0.2.5, 192.0.2.6",
                                            "User-Agent": AGENT}) as http:
            assert (await http.get(path)).status_code == 200

    match = _parse(caplog)
    assert match["claimed"] == "192.0.2.5", f"the head of the header is the client: {match['claimed']!r}"
    assert match["peer"] == f"{VISITOR[0]}:{VISITOR[1]}"


@pytest.mark.asyncio
async def test_a_request_naming_no_client_prints_a_dash(tmp_path, caplog):
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"User-Agent": AGENT}) as http:
            assert (await http.get(path)).status_code == 200

    match = _parse(caplog)
    assert match["claimed"] == "-", f"a request naming no client prints '-': {match['claimed']!r}"


@pytest.mark.asyncio
async def test_the_peer_is_the_socket_address_not_the_claimed_header(tmp_path, caplog):
    """A caller cannot rename itself: the peer stays ``request.client``, and a handler sees the same."""
    svc = _debug_service(tmp_path)
    path = _probe(svc.app)

    with caplog.at_level(logging.INFO, logger="services.webservice.service.WebService"):
        async with _client(svc.app, headers={"CF-Connecting-IP": CLAIMED,
                                            "User-Agent": AGENT}) as http:
            response = await http.get(path)

    match = _parse(caplog)
    assert match["peer"] == f"{VISITOR[0]}:{VISITOR[1]}"
    assert match["claimed"] == CLAIMED
    assert response.json()["peer"] == VISITOR[0], "request.client.host changed inside the handler"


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
    assert match["claimed"] == CLAIMED


# ---------------------------------------------------------- the uvicorn config is left untouched

def test_the_uvicorn_config_keeps_its_own_proxy_settings(tmp_path):
    """Nothing here may make a policy believe a header: the config is the one uvicorn defaults to."""
    svc = _debug_service(tmp_path)
    assert svc.server.config.proxy_headers is True
    assert svc.server.config.forwarded_allow_ips == os.environ.get("FORWARDED_ALLOW_IPS",
                                                                  "127.0.0.1,::1")
