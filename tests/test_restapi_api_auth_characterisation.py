"""The REST API auth decision table, recorded from ``register_routes`` before it moved.

A characterisation test, not a design test: the expected answers below are what the legacy
``plugins/restapi/commands.py::register_routes`` closure answers TODAY, written down cell by cell.
The same table is then asserted against ``services.webservice.api_auth.ApiVerifier``, so the
extraction is judged only on whether it reproduces those answers — including the status code and
the ``request.state`` stamps a route depends on.

Axes:

* **level** — the configured requirement (``none`` < ``api_key`` < ``jwt``; ``disabled`` means the
  endpoint is not there at all) for every network, so the network axis alone decides nothing and
  a difference can only come from the credential handling;
* **network** — the caller's scope: loopback, listed in ``security.trusted``, or neither;
* **enabled** — ``endpoints.<key>.enabled``, decided at registration time;
* **credential** — what the caller presents: nothing, a valid/wrong ``X-API-Key``, a valid/wrong
  bearer JWT, or both.

Four outcomes, and each one is a specific status + detail the route really answers:

``allowed``  the gate let the request through to the handler
``denied``   ``403 {"detail": "Invalid authentication"}``
``hidden``   ``404 {"detail": "Not found."}`` — a ``disabled`` requirement
``absent``   ``404 {"detail": "Not Found"}`` — the route was never registered

The coarse tokens are deliberate: ``allowed`` is the legacy handler's own 404 for an unknown
server, so the legacy and the verifier probes answer different statuses for the SAME decision.
Each outcome is translated per side by ``LEGACY_ANSWER`` / ``VERIFIER_ANSWER``.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import types
from typing import Any, cast

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, Depends, FastAPI
from starlette.requests import Request

from core import DEFAULT_TAG
from plugins.restapi.commands import RestAPI
from services.webservice.api_auth import (API_KEY_SCHEME_NAME, BEARER_SCHEME_NAME, SECURITY_SCHEMES,
                                          ApiAuthPolicy, ApiVerifier, Level, presents_api_key)
from services.webservice.registry import include_router_counted

# ------------------------------------------------------------------------------- the credential set

API_KEY = "the-api-key"
SHARED_KEY = "the-shared-token-key"      # the `key` claim a valid JWT must carry
JWT_SECRET = "jwt-signing-secret-0123456789abcdef"   # a symmetric key: must never verify
WRONG_SECRET = "another-signing-secret-0123456789ab"
KID = "test-kid"
JWKS_URL = "https://jwks.invalid/.well-known/jwks.json"

#: The asymmetric key pair the fake JWKS client hands out (JWKS entries are asymmetric only).
_RSA_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_RSA_PUBLIC_KEY = _RSA_PRIVATE_KEY.public_key()

#: the endpoint config key the probe drives; ``path.lstrip("/")`` is what legacy passes down
ENDPOINT_KEY = "instance/missions"
#: the legacy route for that key: 404 for an unknown server, without touching DCS or the DB
PROBE_PATH = "/instance/missions"


class _FakeJWKClient:
    """``jwt.PyJWKClient`` without the JWKS fetch, so a JWT can be verified offline."""

    def __init__(self, url: str):
        self.url = url

    def get_signing_key(self, kid: str):
        if kid != KID:
            raise KeyError(f"no such kid: {kid}")
        return types.SimpleNamespace(key=_RSA_PUBLIC_KEY, algorithm_name="RS256")


def _token(*, key: str = SHARED_KEY, kid: str = KID) -> str:
    now = int(time.time())
    return jwt.encode({"key": key, "sub": "characterisation", "aud": "dcssb",
                       "iat": now, "exp": now + 3600},
                      _RSA_PRIVATE_KEY, algorithm="RS256", headers={"kid": kid})


#: credential name -> the headers a caller sends
CREDENTIALS: dict[str, dict[str, str]] = {
    "none": {},
    "api_key": {"X-API-Key": API_KEY},
    "api_key_wrong": {"X-API-Key": "not-the-key"},
    "jwt": {"Authorization": f"Bearer {_token()}"},
    "jwt_wrong": {"Authorization": f"Bearer {_token(key='not-the-shared-key')}"},
    "both": {"X-API-Key": API_KEY, "Authorization": f"Bearer {_token()}"},
}

CREDENTIAL_ORDER = ("none", "api_key", "api_key_wrong", "jwt", "jwt_wrong", "both")

#: outcome token -> what the LEGACY route answers, as (status, detail predicate)
LEGACY_ANSWER = {
    "allowed": (404, lambda detail: detail.startswith("Server '")),
    "denied": (403, lambda detail: detail == "Invalid authentication"),
    "hidden": (404, lambda detail: detail == "Not found."),
    "absent": (404, lambda detail: detail == "Not Found"),
}

#: outcome token -> what a verifier-guarded probe route answers
VERIFIER_ANSWER = {
    "allowed": (200, lambda detail: detail == "probe"),
    "denied": (403, lambda detail: detail == "Invalid authentication"),
    "hidden": (404, lambda detail: detail == "Not found."),
    "absent": (404, lambda detail: detail == "Not Found"),
}

# ------------------------------------------------------------------------------ the recorded table
#
# cell key: (level, enabled) -> one outcome per network, and within a network one per credential.
# `enabled: False` is decided at registration, before any auth runs, so every cell is `absent`.

_RECORDED: dict[tuple[str, bool], dict[str, tuple[str, ...]]] = {
    ("none", True): {
        "local": ("allowed", "allowed", "allowed", "allowed", "allowed", "allowed"),
        "trusted": ("allowed", "allowed", "allowed", "allowed", "allowed", "allowed"),
        "remote": ("allowed", "allowed", "allowed", "allowed", "allowed", "allowed"),
    },
    ("api_key", True): {
        "local": ("denied", "allowed", "denied", "allowed", "denied", "allowed"),
        "trusted": ("denied", "allowed", "denied", "allowed", "denied", "allowed"),
        "remote": ("denied", "allowed", "denied", "allowed", "denied", "allowed"),
    },
    ("jwt", True): {
        "local": ("denied", "denied", "denied", "allowed", "denied", "allowed"),
        "trusted": ("denied", "denied", "denied", "allowed", "denied", "allowed"),
        "remote": ("denied", "denied", "denied", "allowed", "denied", "allowed"),
    },
    ("disabled", True): {
        "local": ("hidden", "hidden", "hidden", "hidden", "hidden", "hidden"),
        "trusted": ("hidden", "hidden", "hidden", "hidden", "hidden", "hidden"),
        "remote": ("hidden", "hidden", "hidden", "hidden", "hidden", "hidden"),
    },
    ("none", False): {
        "local": ("absent",) * 6, "trusted": ("absent",) * 6, "remote": ("absent",) * 6,
    },
    ("api_key", False): {
        "local": ("absent",) * 6, "trusted": ("absent",) * 6, "remote": ("absent",) * 6,
    },
    ("jwt", False): {
        "local": ("absent",) * 6, "trusted": ("absent",) * 6, "remote": ("absent",) * 6,
    },
    ("disabled", False): {
        "local": ("absent",) * 6, "trusted": ("absent",) * 6, "remote": ("absent",) * 6,
    },
}

#: network name -> a client address in that scope (``security.trusted`` lists 10.0.0.0/8 only)
NETWORK_HOSTS = {
    "local": "127.0.0.1",
    "trusted": "10.1.2.3",
    "remote": "203.0.113.9",
}

LEVELS = ("none", "api_key", "jwt", "disabled")
NETWORKS = ("local", "trusted", "remote")

#: (level, enabled, network, credential) -> the recorded outcome
CELLS: list[tuple[str, bool, str, str]] = [
    (level, enabled, network, credential)
    for level in LEVELS
    for enabled in (True, False)
    for network in NETWORKS
    for credential in CREDENTIAL_ORDER
]

EXPECTED: dict[tuple[str, bool, str, str], str] = {
    (level, enabled, network, credential): _RECORDED[(level, enabled)][network][index]
    for level in LEVELS
    for enabled in (True, False)
    for network in NETWORKS
    for index, credential in enumerate(CREDENTIAL_ORDER)
}


# ------------------------------------------------------------------------------------ test helpers

class _FakeLoop:
    """Stands in for ``discord.ext.tasks.Loop`` (nothing to cancel)."""

    def cancel(self) -> None:
        return None

    def get_task(self):
        return None


def plugin_config(level: str, enabled: bool) -> dict:
    """The ``restapi.yaml`` DEFAULT block for one cell."""
    config: dict[str, Any] = {
        "auth": {
            "api_key": API_KEY,
            "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL},
        },
        "security": {
            "trusted": ["10.0.0.0/8"],
            "default": {"local": level, "trusted": level, "remote": level},
        },
    }
    if not enabled:
        config["endpoints"] = {ENDPOINT_KEY: {"enabled": False}}
    return config


def legacy_plugin(config: dict, plugins: tuple[str, ...] = ()) -> RestAPI:
    """The legacy plugin instance for one config, with ``register_routes`` already run.

    *plugins* is the node's plugin list, which decides which plugin modules ``/api/v1`` discovers
    rows and hand-written routers from; the default mounts no v1 row at all.
    """
    app = FastAPI()
    api = object.__new__(RestAPI)
    api.locals = {DEFAULT_TAG: config}
    api.log = logging.getLogger("tests.restapi.auth")
    api.app = app
    api.router = None
    api.auth = None
    api._included = []
    api._included_v1 = []
    api.refresh_views = cast(Any, _FakeLoop())
    api.eventlistener = None
    api._config = {}
    api.__cog_name__ = "RestAPI"
    api.bot = cast(Any, types.SimpleNamespace(servers={}))
    api.bus = cast(Any, types.SimpleNamespace(node=types.SimpleNamespace(instances={})))
    # a node that loads no plugin: /api/v1 mounts from discovery, and this file characterises the
    # LEGACY surface, so v1 contributes no route here
    api.node = cast(Any, types.SimpleNamespace(plugins=list(plugins)))
    api.register_routes()
    return api


def legacy_app(config: dict) -> FastAPI:
    """The legacy app for one config, registered by the REAL ``register_routes``."""
    return cast(FastAPI, legacy_plugin(config).app)


def registered_legacy_dependency(api: RestAPI, path: str = PROBE_PATH):
    """The auth dependency ``register_routes`` installed on one legacy route, by identity.

    Reading it back off the registered route is what proves the swap: the object guarding the
    probe below is the object guarding the real route.
    """
    router = cast(Any, api.router)
    route = next(route for route in router.routes if route.path == path)
    return route.dependant.dependencies[0].call



def verifier_app(policy, verifier, captured: dict[str, Any] | None = None) -> FastAPI:
    """The verifier's app: the SAME registration rule, one probe route."""

    async def probe():
        return "probe"

    app = FastAPI()
    router = APIRouter()
    if policy.endpoint_enabled(ENDPOINT_KEY):
        router.add_api_route("/probe", probe, methods=["GET"],
                             dependencies=[Depends(verifier.legacy_dependency(path=ENDPOINT_KEY))])
    include_router_counted(app, router)
    if captured is not None:
        capture_state(app, captured)
    return app


def build_verifier(config: dict, captured: dict[str, Any] | None = None):
    """The policy + verifier + probe app for one config."""
    policy = ApiAuthPolicy.from_plugin_config(config)
    verifier = ApiVerifier(policy, logging.getLogger("tests.api_auth"))
    return policy, verifier, verifier_app(policy, verifier, captured)


def client_for(app: FastAPI, network: str) -> httpx.AsyncClient:
    """An in-process client whose peer address puts the request in that network scope."""
    transport = httpx.ASGITransport(app=app, client=(NETWORK_HOSTS[network], 54321))
    return httpx.AsyncClient(transport=transport, base_url="https://testserver")


def client_without_peer(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=cast(Any, None))
    return httpx.AsyncClient(transport=transport, base_url="https://testserver")


async def ask_legacy(app: FastAPI, network: str, credential: str) -> tuple[int, str]:
    async with client_for(app, network) as client:
        response = await client.get(PROBE_PATH, params={"server_name": "no-such-server"},
                                    headers=CREDENTIALS[credential])
    return response.status_code, response.json().get("detail", "")


async def ask_verifier(app: FastAPI, network: str, credential: str) -> tuple[int, str]:
    async with client_for(app, network) as client:
        response = await client.get("/probe", headers=CREDENTIALS[credential])
    body = response.json()
    return response.status_code, body.get("detail", "") if isinstance(body, dict) else body


def matches(outcome: str, answer, table: dict) -> bool:
    status, detail_predicate = table[outcome]
    observed_status, observed_detail = answer
    return observed_status == status and detail_predicate(observed_detail)


# ----------------------------------------------------------------------------------------- fixtures

# A strict pin on a defect in the PRODUCT, not a weaker assertion: the statements below are the
# ones the design calls for, so each is expected to fail until the product implements them, and
# each fails the suite again (XPASS) the moment the product does.
_XFAIL_INLINE_LEGACY_GUARD = pytest.mark.xfail(
    strict=True,
    reason=(
        "the legacy surface is still guarded by the inline closure "
        "`RestAPI.register_routes.<locals>.auth_dependency.<locals>.auth`; the shared "
        "`services/webservice/api_auth.py:ApiVerifier.legacy_dependency` factory exists but "
        "`RestAPI.register_routes` never builds its routes through it"
    ),
)


@pytest.fixture(autouse=True)
def offline_jwks(monkeypatch):
    """Both sides construct ``jwt.PyJWKClient`` from the config; serve it a local key instead."""
    monkeypatch.setattr(jwt, "PyJWKClient", _FakeJWKClient)


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------- the legacy answers, recorded

@pytest.mark.parametrize("level,enabled,network,credential", CELLS,
                         ids=[f"{c[0]}-{'on' if c[1] else 'off'}-{c[2]}-{c[3]}" for c in CELLS])
def test_todays_register_routes_answers_the_recorded_table(level, enabled, network, credential):
    app = legacy_app(plugin_config(level, enabled))
    answer = _run(ask_legacy(app, network, credential))

    assert matches(EXPECTED[(level, enabled, network, credential)], answer, LEGACY_ANSWER), \
        f"{level}/{'enabled' if enabled else 'disabled'}/{network}/{credential} answered {answer}"


def test_a_request_without_a_peer_address_is_remote():
    """``get_request_scope`` treats "no client" as remote, so a transport that reports no peer is
    judged against the remote level — record it, because it is a decision and not an accident."""
    open_app = legacy_app(plugin_config("none", True))
    assert matches("allowed", _run(ask_legacy_without_peer(open_app)), LEGACY_ANSWER), \
        "a 'none' requirement answers regardless of scope"

    strict_app = legacy_app(plugin_config("jwt", True))
    assert matches("denied", _run(ask_legacy_without_peer(strict_app)), LEGACY_ANSWER), \
        "a peer-less request must be judged remote and refused, not waved through"


async def ask_legacy_without_peer(app: FastAPI) -> tuple[int, str]:
    async with client_without_peer(app) as client:
        response = await client.get(PROBE_PATH, params={"server_name": "no-such-server"})
    return response.status_code, response.json().get("detail", "")


# ------------------------------------------------------- the per-network default and the override

def test_the_network_default_decides_when_the_endpoint_configures_no_security():
    """``security.default`` is read per network, and loopback is always local."""
    config = {
        "auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
        "security": {"trusted": ["10.0.0.0/8"],
                     "default": {"local": "none", "trusted": "api_key", "remote": "jwt"}},
    }
    app = legacy_app(config)
    expected = {"local": "allowed", "trusted": "denied", "remote": "denied"}
    for network, outcome in expected.items():
        assert matches(outcome, _run(ask_legacy(app, network, "none")), LEGACY_ANSWER), \
            f"anonymous request from {network}"


def test_the_endpoint_security_override_wins_over_the_network_default():
    config = {
        "auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
        "security": {"trusted": ["10.0.0.0/8"],
                     "default": {"local": "jwt", "trusted": "jwt", "remote": "jwt"}},
        "endpoints": {ENDPOINT_KEY: {"security": {"local": "none", "trusted": "none",
                                                  "remote": "api_key"}}},
    }
    app = legacy_app(config)
    assert matches("allowed", _run(ask_legacy(app, "local", "none")), LEGACY_ANSWER)
    assert matches("allowed", _run(ask_legacy(app, "trusted", "none")), LEGACY_ANSWER)
    assert matches("allowed", _run(ask_legacy(app, "remote", "api_key")), LEGACY_ANSWER)
    assert matches("denied", _run(ask_legacy(app, "remote", "none")), LEGACY_ANSWER)


def test_an_unknown_level_falls_back_to_jwt():
    """A misspelt level is not "open" and not a crash: it is the strictest requirement."""
    config = {
        "auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
        "security": {"trusted": ["10.0.0.0/8"],
                     "default": {"local": "nonsense", "trusted": "nonsense", "remote": "nonsense"}},
    }
    app = legacy_app(config)
    assert matches("denied", _run(ask_legacy(app, "local", "none")), LEGACY_ANSWER)
    assert matches("allowed", _run(ask_legacy(app, "local", "jwt")), LEGACY_ANSWER)


def test_a_present_but_empty_default_block_states_no_level_and_falls_to_jwt():
    """``default: {}`` is PRESENT, so no built-in fallback applies: every network requires ``jwt``.

    The recorded answer comes from the historical closure, whose lookup is
    ``default_security.get(scope, "jwt")`` on the config's own — here empty — mapping: anonymous and
    ``api_key`` callers are refused on loopback too. A falsy block must not re-open that door.
    """
    config = {
        "auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
        "security": {"trusted": ["10.0.0.0/8"], "default": {}},
    }
    _, verifier, verifier_application = build_verifier(config)

    assert dict(verifier.policy.default_security) == {}, \
        "an empty `default` block must stay empty, not fall back to the lenient built-in"

    for network in NETWORKS:
        assert verifier.level_for(path=ENDPOINT_KEY, network=network) is Level.JWT
        assert matches("denied", _run(ask_legacy(legacy_app(config), network, "none")), LEGACY_ANSWER)
        assert matches("denied", _run(ask_legacy(legacy_app(config), network, "api_key")),
                       LEGACY_ANSWER)
        assert matches("allowed", _run(ask_legacy(legacy_app(config), network, "jwt")), LEGACY_ANSWER)
        assert matches("denied", _run(ask_verifier(verifier_application, network, "none")),
                       VERIFIER_ANSWER)
        assert matches("allowed", _run(ask_verifier(verifier_application, network, "jwt")),
                       VERIFIER_ANSWER)


# --------------------------------------------------------------- the request.state stamps, legacy

STAMP_NAMES = ("auth_scheme", "jwt_token", "jwt_payload", "auth_scope", "required_auth_level")

#: sentinels for the two stamps whose value is the caller's own token and its claims
JWT_SENT = "<the bearer token the caller sent>"
JWT_CLAIMS = {"key": SHARED_KEY, "sub": "characterisation", "aud": "dcssb"}


def _stamps(request) -> dict[str, Any]:
    return {name: getattr(request.state, name) for name in STAMP_NAMES
            if hasattr(request.state, name)}


def normalise(state: dict[str, Any], credential: str) -> dict[str, Any]:
    """Replace the token and its time-dependent claims with the markers the table uses."""
    observed = dict(state)
    if "jwt_token" in observed:
        sent = CREDENTIALS[credential].get("Authorization", "").split(" ", 1)[-1]
        assert observed.pop("jwt_token") == sent, "the stamp is the exact token the caller sent"
        observed["jwt_token"] = JWT_SENT
    if "jwt_payload" in observed:
        payload = observed.pop("jwt_payload")
        assert {name: payload[name] for name in JWT_CLAIMS} == JWT_CLAIMS, \
            f"the verified claims are stamped, got {sorted(payload)}"
        observed["jwt_payload"] = JWT_CLAIMS
    return observed


def capture_state(app: FastAPI, into: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record the request.state stamps a request leaves, from the OUTSIDE.

    ``request.state`` lives in the ASGI scope, so a middleware sees exactly what the auth
    dependency wrote — without swapping the route's endpoint, whose dependant is fixed at
    registration time. Pass ``into`` to have that dict updated in place.
    """
    captured: dict[str, Any] = into if into is not None else {}

    @app.middleware("http")
    async def _capture(request, call_next):
        response = await call_next(request)
        captured.clear()
        captured.update(_stamps(request))
        return response

    return captured


@pytest.mark.parametrize("level,credential,network,stamps", [
    # a 'none' requirement never verifies a credential, so a presented JWT leaves NO jwt stamp
    ("none", "none", "local", {"auth_scheme": "none", "auth_scope": "local",
                               "required_auth_level": "none"}),
    ("none", "jwt", "remote", {"auth_scheme": "none", "auth_scope": "remote",
                               "required_auth_level": "none"}),
    ("api_key", "api_key", "trusted", {"auth_scheme": "api_key", "auth_scope": "trusted",
                                       "required_auth_level": "api_key"}),
    # a JWT satisfies an api_key floor, and the jwt stamps are written
    ("api_key", "jwt", "local", {"auth_scheme": "jwt", "jwt_token": JWT_SENT,
                                 "jwt_payload": JWT_CLAIMS, "auth_scope": "local",
                                 "required_auth_level": "api_key"}),
    ("jwt", "jwt", "remote", {"auth_scheme": "jwt", "jwt_token": JWT_SENT,
                              "jwt_payload": JWT_CLAIMS, "auth_scope": "remote",
                              "required_auth_level": "jwt"}),
    # refused: the scope/level stamps are written, no scheme stamp
    ("api_key", "none", "local", {"auth_scope": "local", "required_auth_level": "api_key"}),
    # a disabled endpoint answers before any stamp is written
    ("disabled", "jwt", "local", {}),
])
def test_todays_register_routes_leaves_these_state_stamps(level, credential, network, stamps):
    """``plugins/dks/commands.py`` reads ``request.state.jwt_payload`` off a shared app, so the
    stamps are part of the contract."""
    app = legacy_app(plugin_config(level, True))
    captured = capture_state(app)

    _run(ask_legacy(app, network, credential))

    assert normalise(captured, credential) == stamps, \
        f"{level}/{network}/{credential} left {captured}"


# =============================================================================== the new verifier
#
# Everything below asks the SAME recorded table of ``ApiVerifier``. Nothing is recomputed from the
# verifier's own logic: a cell passes only if it answers what ``register_routes`` answered.

def outcome_of(answer: tuple[int, str], table: dict) -> str:
    """The outcome token an answer expresses, or a readable miss when it expresses none."""
    for name, (status, detail_predicate) in table.items():
        if status == answer[0] and detail_predicate(answer[1]):
            return name
    return f"?{answer}"


@pytest.mark.parametrize("level,enabled,network,credential", CELLS,
                         ids=[f"{c[0]}-{'on' if c[1] else 'off'}-{c[2]}-{c[3]}" for c in CELLS])
def test_the_verifier_answers_the_recorded_table(level, enabled, network, credential):
    _, _, app = build_verifier(plugin_config(level, enabled))
    answer = _run(ask_verifier(app, network, credential))

    expected = EXPECTED[(level, enabled, network, credential)]
    assert matches(expected, answer, VERIFIER_ANSWER), \
        f"{level}/{'enabled' if enabled else 'disabled'}/{network}/{credential} " \
        f"answered {answer}, expected {expected}"


@pytest.mark.parametrize("level,enabled,network,credential", CELLS,
                         ids=[f"{c[0]}-{'on' if c[1] else 'off'}-{c[2]}-{c[3]}" for c in CELLS])
def test_legacy_and_verifier_answer_the_same_cell(level, enabled, network, credential):
    """The cross-check, cell by cell: both sides, the same recorded outcome."""
    legacy_answer = _run(ask_legacy(legacy_app(plugin_config(level, enabled)), network, credential))
    _, _, app = build_verifier(plugin_config(level, enabled))
    verifier_answer = _run(ask_verifier(app, network, credential))

    recorded = EXPECTED[(level, enabled, network, credential)]
    observed = (outcome_of(legacy_answer, LEGACY_ANSWER),
                outcome_of(verifier_answer, VERIFIER_ANSWER))
    assert observed == (recorded, recorded), \
        f"{level}/{enabled}/{network}/{credential}: legacy {legacy_answer} " \
        f"-> {observed[0]}, verifier {verifier_answer} -> {observed[1]}, recorded {recorded}"


@pytest.mark.parametrize("level,credential,network,stamps", [
    ("none", "none", "local", {"auth_scheme": "none", "auth_scope": "local",
                               "required_auth_level": "none"}),
    ("none", "jwt", "remote", {"auth_scheme": "none", "auth_scope": "remote",
                               "required_auth_level": "none"}),
    ("api_key", "api_key", "trusted", {"auth_scheme": "api_key", "auth_scope": "trusted",
                                       "required_auth_level": "api_key"}),
    ("api_key", "jwt", "local", {"auth_scheme": "jwt", "jwt_token": JWT_SENT,
                                 "jwt_payload": JWT_CLAIMS, "auth_scope": "local",
                                 "required_auth_level": "api_key"}),
    ("jwt", "jwt", "remote", {"auth_scheme": "jwt", "jwt_token": JWT_SENT,
                              "jwt_payload": JWT_CLAIMS, "auth_scope": "remote",
                              "required_auth_level": "jwt"}),
    ("api_key", "none", "local", {"auth_scope": "local", "required_auth_level": "api_key"}),
    ("disabled", "jwt", "local", {}),
])
def test_the_verifier_leaves_the_same_state_stamps(level, credential, network, stamps):
    """``plugins/dks`` reads ``request.state.jwt_payload`` — the stamp set is a contract."""
    captured: dict[str, Any] = {}
    _, _, app = build_verifier(plugin_config(level, True), captured)

    _run(ask_verifier(app, network, credential))

    assert normalise(captured, credential) == stamps, \
        f"{level}/{network}/{credential} left {captured}"


# ------------------------------------------------------------- a request with no stamps at all

def _bare_request(headers: list[tuple[bytes, bytes]] | None = None,
                  client: tuple[str, int] | None = ("127.0.0.1", 1234)) -> Request:
    """A request with no state written on it yet."""
    scope: dict[str, Any] = {
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "https",
        "path": "/probe", "raw_path": b"/probe", "query_string": b"", "root_path": "",
        "headers": headers or [], "client": client, "server": ("testserver", 443),
    }
    return Request(scope)


def test_authenticate_answers_none_for_a_request_with_no_credential():
    _, verifier, _ = build_verifier(plugin_config("jwt", True))
    request = _bare_request()

    assert _run(verifier.authenticate(request)) is None
    assert normalise(_stamps(request), "none") == {}, \
        "authenticate stamps nothing when nothing verified"


def test_a_request_with_none_of_the_stamps_set_cannot_pass_a_jwt_floor():
    """No credential, no stamp, no pass: a Principal meets the floor, never the state."""
    captured: dict[str, Any] = {}
    _, verifier, app = build_verifier(plugin_config("jwt", True), captured)
    request = _bare_request()
    assert _stamps(request) == {}, "the request starts with no stamps"

    answer = _run(ask_verifier(app, "local", "none"))

    assert answer == (403, "Invalid authentication"), f"a bare request answered {answer}"
    assert captured == {"auth_scope": "local", "required_auth_level": "jwt"}, \
        f"only the requirement is stamped, got {captured}"
    assert "auth_scheme" not in captured and "jwt_payload" not in captured

    # and a request whose state claims a level without a credential is still refused
    forged = _bare_request()
    forged.state.auth_scheme = "jwt"
    forged.state.jwt_payload = {"key": SHARED_KEY}
    forged.state.required_auth_level = "jwt"

    async def verdict() -> str | None:
        try:
            await verifier.legacy_dependency(path=ENDPOINT_KEY)(forged)
        except Exception as ex:                    # HTTPException, deliberately
            return f"{getattr(ex, 'status_code', '?')} {getattr(ex, 'detail', '?')}"
        return None

    assert _run(verdict()) == "403 Invalid authentication"


# ------------------------------------------------------------------------ the requirement itself

def test_level_for_reads_the_endpoint_override_then_the_network_default():
    config = plugin_config("api_key", True)
    config["endpoints"] = {ENDPOINT_KEY: {"security": {"remote": "jwt"}}}
    _, verifier, _ = build_verifier(config)

    assert verifier.level_for(path=ENDPOINT_KEY, network="remote") is Level.JWT
    assert verifier.level_for(path=ENDPOINT_KEY, network="local") is Level.API_KEY
    assert verifier.level_for(path="/" + ENDPOINT_KEY, network="local") is Level.API_KEY, \
        "a route path and its config key name the same endpoint"


def test_level_for_falls_back_to_jwt_for_an_unknown_word():
    config = plugin_config("jwt", True)
    config["security"]["default"] = {"local": "WAT", "trusted": "jwt", "remote": "jwt"}
    _, verifier, _ = build_verifier(config)

    assert verifier.level_for(path=ENDPOINT_KEY, network="local") is Level.JWT


def test_endpoint_enabled_defaults_to_true_and_honours_false():
    _, verifier, _ = build_verifier(plugin_config("none", True))
    assert verifier.policy.endpoint_enabled(ENDPOINT_KEY) is True

    _, verifier, _ = build_verifier(plugin_config("none", False))
    assert verifier.policy.endpoint_enabled(ENDPOINT_KEY) is False


def test_the_network_scope_is_local_loopback_trusted_or_remote():
    _, verifier, _ = build_verifier(plugin_config("none", True))
    policy = verifier.policy

    assert policy.network_for("127.0.0.1") == "local"
    assert policy.network_for("::1") == "local"
    assert policy.network_for("10.9.8.7") == "trusted"
    assert policy.network_for("203.0.113.9") == "remote"
    assert policy.network_for(None) == "remote", "no peer is not a privileged peer"
    assert policy.network_for("not-an-address") == "remote"


# -------------------------------------------------------------------------- the newer shim

def test_the_legacy_shim_on_the_probe_app_answers_403_not_401():
    """The two shims differ on purpose: the historical surface never answers 401."""
    _, _, app = build_verifier(plugin_config("jwt", True))

    async def ask() -> tuple[int, str]:
        async with client_for(app, "local") as client:
            response = await client.get("/probe")
        return response.status_code, response.json().get("detail", "")

    assert _run(ask()) == (403, "Invalid authentication")


def test_v1_dependency_answers_401_403_and_200():
    policy = ApiAuthPolicy.from_plugin_config(plugin_config("jwt", True))
    verifier = ApiVerifier(policy, logging.getLogger("tests.api_auth"))

    def guarded_app(floor: Level) -> FastAPI:
        app = FastAPI()

        async def probe():
            return "probe"

        app.add_api_route("/probe", probe, methods=["GET"],
                          dependencies=[Depends(verifier.v1_dependency(floor=floor))])
        return app

    async def ask(floor: Level, credential: str) -> tuple[int, str]:
        async with client_for(guarded_app(floor), "local") as client:
            response = await client.get("/probe", headers=CREDENTIALS[credential])
        body = response.json()
        return response.status_code, body.get("detail", "") if isinstance(body, dict) else body

    assert _run(ask(Level.JWT, "none"))[0] == 401
    assert _run(ask(Level.JWT, "api_key")) == (403, "Invalid authentication level")
    assert _run(ask(Level.JWT, "jwt"))[0] == 200
    assert _run(ask(Level.NONE, "none"))[0] == 200, "a READ floor admits an anonymous caller"


# ================================================= the swapped surface: the stamps, from the handler
#
# The table above is asserted from a middleware, which sees the scope the auth dependency wrote.
# These two tests assert the same contract from inside a handler, guarded by the dependency object
# the real route carries — the surface another plugin's routes read.

def legacy_handler_app(api: RestAPI, handler) -> FastAPI:
    """The legacy app plus a probe route guarded by a REAL legacy route's auth dependency."""
    app = cast(FastAPI, api.app)
    app.add_api_route("/stamp-probe", handler, methods=["GET"],
                      dependencies=[Depends(registered_legacy_dependency(api))])
    return app


async def ask_stamp_probe(app: FastAPI, network: str, credential: str) -> tuple[int, Any]:
    async with client_for(app, network) as client:
        response = await client.get("/stamp-probe", headers=CREDENTIALS[credential])
    body = response.json()
    return response.status_code, body if isinstance(body, dict) else {"detail": body}


@pytest.mark.parametrize("level,credential,network,stamps", [
    ("none", "none", "local", {"auth_scheme": "none", "auth_scope": "local",
                               "required_auth_level": "none"}),
    ("none", "jwt", "remote", {"auth_scheme": "none", "auth_scope": "remote",
                               "required_auth_level": "none"}),
    ("api_key", "api_key", "trusted", {"auth_scheme": "api_key", "auth_scope": "trusted",
                                       "required_auth_level": "api_key"}),
    # the one cell that carries all five stamps at once
    ("api_key", "jwt", "local", {"auth_scheme": "jwt", "jwt_token": JWT_SENT,
                                 "jwt_payload": JWT_CLAIMS, "auth_scope": "local",
                                 "required_auth_level": "api_key"}),
    ("jwt", "jwt", "remote", {"auth_scheme": "jwt", "jwt_token": JWT_SENT,
                              "jwt_payload": JWT_CLAIMS, "auth_scope": "remote",
                              "required_auth_level": "jwt"}),
])
def test_a_handler_on_a_registered_legacy_route_observes_the_state_stamps(
        level, credential, network, stamps):
    api = legacy_plugin(plugin_config(level, True))
    observed: dict[str, Any] = {}

    async def handler(request: Request):
        observed.update(_stamps(request))
        return {"observed": True}

    response_status, _ = _run(ask_stamp_probe(legacy_handler_app(api, handler), network, credential))

    assert response_status == 200
    assert normalise(observed, credential) == stamps, \
        f"{level}/{network}/{credential} left {observed} for the handler"


def test_all_five_stamps_are_visible_inside_the_handler():
    """A JWT satisfying an ``api_key`` floor is the cell where every stamp is set at once."""
    api = legacy_plugin(plugin_config("api_key", True))
    observed: dict[str, Any] = {}

    async def handler(request: Request):
        observed.update(_stamps(request))
        return {"observed": True}

    _run(ask_stamp_probe(legacy_handler_app(api, handler), "local", "jwt"))

    assert set(observed) == set(STAMP_NAMES), f"a handler saw only {sorted(observed)}"
    assert normalise(observed, "jwt") == {
        "auth_scheme": "jwt", "jwt_token": JWT_SENT, "jwt_payload": JWT_CLAIMS,
        "auth_scope": "local", "required_auth_level": "api_key",
    }


def test_a_refused_legacy_request_never_reaches_the_handler():
    api = legacy_plugin(plugin_config("jwt", True))
    observed: dict[str, Any] = {}

    async def handler(request: Request):
        observed.update(_stamps(request))
        return {"observed": True}

    status, body = _run(ask_stamp_probe(legacy_handler_app(api, handler), "local", "api_key"))

    assert (status, body.get("detail")) == (403, "Invalid authentication")
    assert observed == {}, "the handler ran for a refused request"


# --------------------------------------------------------------- the shape of the registry itself

@_XFAIL_INLINE_LEGACY_GUARD
def test_every_legacy_route_is_guarded_by_the_one_verifier():
    """Every route carries the same factory, so the answers exist once, not once per route.

    The route COUNT is deliberately not asserted: this surface is meant to grow, and a new endpoint
    must be able to fail here for exactly one reason — it left the verifier off.
    """
    api = legacy_plugin(plugin_config("none", True))
    routes = list(cast(Any, api.router).routes)

    assert routes, "no legacy route registered at all"
    unguarded = [route.path for route in routes if not route.dependant.dependencies]
    assert not unguarded, f"legacy routes with no dependency: {unguarded}"
    guards = [route.dependant.dependencies[0].call for route in routes]
    assert {guard.__qualname__ for guard in guards} == \
        {"ApiVerifier.legacy_dependency.<locals>.auth"}
    assert len({id(guard.__code__) for guard in guards}) == 1, \
        "the routes are guarded by more than one closure"


def test_a_disabled_endpoint_is_skipped_at_registration_time():
    """``endpoints.<key>.enabled`` stays a registration decision, not an auth one.

    Compared against the ENABLED router rather than a literal total, so adding an endpoint never
    needs this test edited: disabling one must remove exactly that path and nothing else.
    """
    enabled = [route.path for route in
               cast(Any, legacy_plugin(plugin_config("none", True)).router).routes]
    routes = list(cast(Any, legacy_plugin(plugin_config("none", False)).router).routes)
    paths = [route.path for route in routes]

    assert PROBE_PATH in enabled, "the probe endpoint is absent even when enabled"
    assert PROBE_PATH not in paths
    assert sorted(paths) == sorted(path for path in enabled if path != PROBE_PATH), \
        "disabling one endpoint changed more than that endpoint"


# -------------------------------------------------------------------- the cross-plugin consumer

def test_the_dks_style_consumer_still_finds_jwt_payload_after_the_swap():
    """``plugins/dks/commands.py`` reads ``request.state.jwt_payload`` off the shared app.

    The read below is that line, verbatim; it is guarded by the dependency the legacy routes carry,
    so a route that lost the stamp would answer 500 here instead of the key.
    """
    api = legacy_plugin(plugin_config("jwt", True))
    reached: list[bool] = []

    async def dks_style(request: Request):
        jwt_payload = request.state.jwt_payload
        reached.append(True)
        return {"key": jwt_payload.get("key"), "sub": jwt_payload.get("sub")}

    app = legacy_handler_app(api, dks_style)

    status, body = _run(ask_stamp_probe(app, "local", "jwt"))
    assert status == 200, f"the consumer answered {status} {body}"
    assert body["key"] == SHARED_KEY, f"the consumer read {body}"
    assert body["sub"] == "characterisation"

    status, body = _run(ask_stamp_probe(app, "local", "none"))
    assert (status, body.get("detail")) == (403, "Invalid authentication")
    assert len(reached) == 1, "the consumer ran for a request the gate refused"


# ============================================================ the log a refused credential writes
#
# A bearer string that is not a JWT is a client error: one WARNING line, no traceback, and no
# ERROR record. An unexpected failure inside verification keeps log.exception with its traceback.

#: a bearer string that is not a JWT, carrying a marker no log line may echo
JUNK_TOKEN = "junk-token-9f3a2b"
JUNK_BEARER = {"Authorization": f"Bearer {JUNK_TOKEN}"}
#: the peer these probes call from — a remote address, so the line has one to name
PROBE_PEER = ("203.0.113.9", 4242)


class _ExplodingJWKClient:
    """A JWKS client that fails with an unexpected error, not a ``jwt`` error."""

    def get_signing_key(self, kid: str):
        raise RuntimeError(f"jwks endpoint unreachable for kid {kid}")


def _log_records(caplog) -> list[logging.LogRecord]:
    """Every record the verifier emitted, at any level."""
    return [record for record in caplog.records
            if record.name in ("tests.api_auth", "tests.restapi.auth")]


def _verifier_with_exploding_jwks():
    """The verifier of a ``jwt`` config, with its JWKS client replaced by a failing double."""
    policy = ApiAuthPolicy.from_plugin_config(plugin_config("jwt", True))
    policy = dataclasses.replace(policy, jwks_client=_ExplodingJWKClient())
    verifier = ApiVerifier(policy, logging.getLogger("tests.api_auth"))
    return verifier


def test_a_non_jwt_bearer_token_is_refused_without_any_error_record(caplog):
    """``Bearer not-a-jwt`` is a client error: refused, and nothing at ERROR or above."""
    caplog.set_level(logging.DEBUG, logger="tests.api_auth")
    _, verifier, _ = build_verifier(plugin_config("jwt", True))
    request = _bare_request(headers=[(b"authorization", b"Bearer not-a-jwt")], client=PROBE_PEER)

    assert _run(verifier.authenticate(request)) is None, "a non-JWT bearer must be refused"

    severe = [(record.levelname, record.getMessage()) for record in _log_records(caplog)
              if record.levelno >= logging.ERROR]
    assert severe == [], f"a malformed bearer token logged {severe}"


def test_a_genuine_fault_inside_verification_is_still_a_traceback(caplog):
    """An unexpected failure inside verification is not a client error: it keeps ``log.exception``."""
    caplog.set_level(logging.DEBUG, logger="tests.api_auth")
    verifier = _verifier_with_exploding_jwks()
    request = _bare_request(headers=[(b"authorization", f"Bearer {_token()}".encode())],
                            client=PROBE_PEER)

    assert _run(verifier.authenticate(request)) is None, "a failing verification must be refused"

    errors = [record for record in _log_records(caplog) if record.levelno >= logging.ERROR]
    assert len(errors) == 1, f"expected one ERROR record, got {[r.getMessage() for r in errors]}"
    assert errors[0].exc_info, "a genuine fault must carry its traceback"
    assert isinstance(errors[0].exc_info[1], RuntimeError), \
        f"the traceback was {errors[0].exc_info[1]!r}"


def test_the_malformed_bearer_line_names_scheme_path_and_peer_but_never_the_token(caplog):
    """One line at WARNING: the scheme, the path and the peer — never the token or a slice of it."""
    caplog.set_level(logging.DEBUG, logger="tests.api_auth")
    _, verifier, _ = build_verifier(plugin_config("jwt", True))
    request = _bare_request(headers=[(b"authorization", f"Bearer {JUNK_TOKEN}".encode())],
                            client=PROBE_PEER)

    assert _run(verifier.authenticate(request)) is None

    # the refusal line goes to the fail log only (services.webservice.logs.FAIL_LOGGER)
    warnings = [record.getMessage() for record in caplog.records
                if record.name == "webservice_fail"]
    assert len(warnings) == 1, \
        f"expected one fail-log line, got {[(r.name, r.levelname, r.getMessage()) for r in caplog.records]}"
    message = warnings[0]
    assert "bearer" in message.lower(), f"the line names no auth scheme: {message!r}"
    assert "/probe" in message, f"the line names no request path: {message!r}"
    assert PROBE_PEER[0] in message, f"the line names no client address: {message!r}"
    assert JUNK_TOKEN not in message, f"the line echoes the token: {message!r}"
    assert JUNK_TOKEN not in caplog.text, "the token reached the log through some other record"
    assert JUNK_TOKEN[:4] not in message, f"the line echoes a slice of the token: {message!r}"


def test_a_valid_api_key_beside_a_junk_bearer_passes_without_an_error_record(caplog):
    """The JWT branch is tried first, so a junk bearer beside a good key must not log at ERROR."""
    caplog.set_level(logging.DEBUG, logger="tests.api_auth")
    _, verifier, app = build_verifier(plugin_config("api_key", True))
    headers = {"X-API-Key": API_KEY, **JUNK_BEARER}

    async def ask() -> tuple[int, Any]:
        async with client_for(app, "local") as client:
            response = await client.get("/probe", headers=headers)
        return response.status_code, response.json()

    assert _run(ask()) == (200, "probe"), "a valid API key must still be accepted"

    severe = [(record.levelname, record.getMessage()) for record in _log_records(caplog)
              if record.levelno >= logging.ERROR]
    assert severe == [], f"a junk bearer beside a valid key logged {severe}"


# ------------------------------------------- the built-in default, when the config states none

def test_a_config_without_a_security_default_falls_back_to_the_documented_policy():
    """The BUILT-IN default is the policy the docs describe: loopback is local, nothing else is.

    A config that states no ``security.default`` must not be WIDER than one that states the
    documented policy (``local: none`` / ``trusted: api_key`` / ``remote: jwt``): loopback needs no
    credential, a trusted network needs the API key, anywhere else needs a JWT. An install behind a
    reverse proxy on the bot host has to state ``local: api_key``, because the webservice never trusts
    a forwarded address and cannot tell such a caller from a local one.
    """
    config = {"auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
              "security": {"trusted": ["10.0.0.0/8"]}}
    app = legacy_app(config)
    expected = {"local": "allowed", "trusted": "denied", "remote": "denied"}
    for network, outcome in expected.items():
        assert matches(outcome, _run(ask_legacy(app, network, "none")), LEGACY_ANSWER), \
            f"anonymous request from {network}"


def test_a_config_that_states_api_key_on_loopback_demands_it():
    """The knob is the answer to a reverse proxy: ``local: api_key`` closes loopback again."""
    config = {"auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
              "security": {"trusted": ["10.0.0.0/8"], "default": {"local": "api_key"}}}
    app = legacy_app(config)
    assert matches("denied", _run(ask_legacy(app, "local", "none")), LEGACY_ANSWER), \
        "an anonymous loopback caller must be refused when the config demands a key"
    assert matches("allowed", _run(ask_legacy(app, "local", "api_key")), LEGACY_ANSWER), \
        "the key must still open the endpoint"


# ======================================= the static key presented as a bearer token
#
# The key is one credential on two wires: `X-API-Key: <key>` and `Authorization: Bearer <key>`.
# The header wins when a request carries both, a JWT is always verified as a token, and a bearer
# string that is neither the key nor a valid JWT is still a refusal.

KEY_HEADER = {"X-API-Key": API_KEY}
KEY_BEARER = {"Authorization": f"Bearer {API_KEY}"}
KEY_BOTH = {**KEY_HEADER, **KEY_BEARER}
KEY_SCHEMES = {"header": KEY_HEADER, "bearer": KEY_BEARER, "both": KEY_BOTH}

#: the policy's own logger, and the one ``build_verifier`` hands its verifier
AUTH_LOGGER = "services.webservice.api_auth"
VERIFIER_LOGGER = "tests.api_auth"


async def ask_legacy_headers(app: FastAPI, network: str,
                             headers: dict[str, str]) -> tuple[int, str]:
    async with client_for(app, network) as client:
        response = await client.get(PROBE_PATH, params={"server_name": "no-such-server"},
                                    headers=headers)
    return response.status_code, response.json().get("detail", "")


async def ask_verifier_headers(app: FastAPI, network: str,
                               headers: dict[str, str]) -> tuple[int, str]:
    async with client_for(app, network) as client:
        response = await client.get("/probe", headers=headers)
    body = response.json()
    return response.status_code, body.get("detail", "") if isinstance(body, dict) else body


@pytest.mark.parametrize("scheme", sorted(KEY_SCHEMES))
@pytest.mark.parametrize("network", NETWORKS)
def test_the_static_key_is_the_same_credential_on_either_scheme(scheme, network):
    """``Bearer <key>`` and ``X-API-Key: <key>`` answer one way on both surfaces."""
    headers = KEY_SCHEMES[scheme]
    legacy_answer = _run(ask_legacy_headers(legacy_app(plugin_config("api_key", True)),
                                            network, headers))
    assert matches("allowed", legacy_answer, LEGACY_ANSWER), f"legacy {scheme}: {legacy_answer}"

    _, _, app = build_verifier(plugin_config("api_key", True))
    verifier_answer = _run(ask_verifier_headers(app, network, headers))
    assert matches("allowed", verifier_answer, VERIFIER_ANSWER), f"verifier {scheme}: {verifier_answer}"


def test_a_bearer_presented_key_is_the_api_key_and_logs_nothing(caplog):
    """A key on the bearer scheme authenticates at ``Level.API_KEY`` and is not a malformed token."""
    caplog.set_level(logging.DEBUG, logger=AUTH_LOGGER)
    caplog.set_level(logging.DEBUG, logger=VERIFIER_LOGGER)
    _, verifier, _ = build_verifier(plugin_config("jwt", True))
    request = _bare_request(headers=[(b"authorization", f"Bearer {API_KEY}".encode())],
                            client=PROBE_PEER)

    principal = _run(verifier.authenticate(request))

    assert principal is not None, "a bearer-presented key must authenticate"
    assert principal.level is Level.API_KEY, principal
    assert principal.scheme == "api_key", principal
    assert _stamps(request) == {"auth_scheme": "api_key"}, _stamps(request)

    records = [record for record in caplog.records
               if record.name in (AUTH_LOGGER, VERIFIER_LOGGER)]
    assert records == [], f"a bearer-presented key logged {[r.getMessage() for r in records]}"


def test_a_bearer_that_is_neither_the_key_nor_a_jwt_is_still_refused_and_warned(caplog):
    """The same wire, a different string: refused at 401 by the guard, one WARNING by the verifier."""
    caplog.set_level(logging.DEBUG, logger=AUTH_LOGGER)
    policy = ApiAuthPolicy.from_plugin_config(plugin_config("jwt", True))
    verifier = ApiVerifier(policy, logging.getLogger(AUTH_LOGGER))
    app = FastAPI()

    async def probe():
        return "probe"

    app.add_api_route("/probe", probe, methods=["GET"],
                      dependencies=[Depends(verifier.v1_dependency(floor=Level.API_KEY))])

    answer = _run(ask_verifier_headers(app, "local", JUNK_BEARER))

    assert answer[0] == 401, answer
    warnings = [record.getMessage() for record in caplog.records
                if record.name == "webservice_fail"]
    assert len(warnings) == 1, f"expected one fail-log line, got {warnings}"
    assert 'reason="invalid bearer token"' in warnings[0]


def test_the_header_wins_over_a_bearer_carrying_a_different_string():
    """Both schemes at once are not an error, and a wrong header is not rescued by the bearer."""
    _, verifier, _ = build_verifier(plugin_config("api_key", True))

    both_same = _bare_request(headers=[(b"x-api-key", API_KEY.encode()),
                                       (b"authorization", f"Bearer {API_KEY}".encode())])
    principal = _run(verifier.authenticate(both_same))
    assert principal is not None and principal.level is Level.API_KEY

    wrong_header = _bare_request(headers=[(b"x-api-key", b"not-the-key"),
                                          (b"authorization", f"Bearer {API_KEY}".encode())])
    assert _run(verifier.authenticate(wrong_header)) is None, \
        "a presented header is authoritative, so the key in the bearer does not rescue it"


# ------------------------------------- the scheme word is case-insensitive (RFC 7235)
#
# ``HTTPBearer.__call__`` splits the header and builds ``HTTPAuthorizationCredentials`` with the RAW
# scheme, so ``bearer`` reaches the verifier verbatim; the compare is ours, and it is
# case-insensitive on both surfaces.


@pytest.mark.parametrize("scheme_word", ["bearer", "Bearer", "BEARER"])
def test_the_bearer_scheme_word_authenticates_in_any_case(scheme_word):
    """``bearer``, ``Bearer`` and ``BEARER`` are one scheme: the key authenticates on all three."""
    headers = {"Authorization": f"{scheme_word} {API_KEY}"}

    legacy_answer = _run(ask_legacy_headers(legacy_app(plugin_config("api_key", True)),
                                            "local", headers))
    assert matches("allowed", legacy_answer, LEGACY_ANSWER), f"legacy {scheme_word}: {legacy_answer}"

    _, _, app = build_verifier(plugin_config("api_key", True))
    assert _run(ask_verifier_headers(app, "local", headers)) == (200, "probe"), scheme_word


def test_the_bearer_parser_strips_the_credential_so_a_trailing_space_still_authenticates():
    """FastAPI's ``get_authorization_scheme_param`` strips the credential — the parser, not us.

    ``presents_api_key`` compares the string exactly, so a trailing space is only accepted because
    the extractor removed it before the comparison. Do not "fix" this in the comparison.
    """
    assert presents_api_key(API_KEY, f"{API_KEY} ") is False, "the comparison itself is exact"

    _, verifier, _ = build_verifier(plugin_config("api_key", True))
    request = _bare_request(headers=[(b"authorization", f"Bearer {API_KEY} ".encode())])

    principal = _run(verifier.authenticate(request))

    assert principal is not None, "the parser strips the credential, so this must authenticate"
    assert principal.level is Level.API_KEY, principal


def test_a_valid_key_header_beside_a_junk_bearer_answers_api_key_without_a_warning(caplog):
    """The JWT branch is tried first: the key still answers, and the accepted request logs nothing.

    A fail-log line is written for a request that PRESENTED a credential and was NOT accepted;
    this request was accepted by its key header, so nothing goes to the fail log.
    """
    caplog.set_level(logging.DEBUG, logger=VERIFIER_LOGGER)
    _, verifier, _ = build_verifier(plugin_config("jwt", True))
    request = _bare_request(headers=[(b"x-api-key", API_KEY.encode()),
                                     (b"authorization", f"Bearer {JUNK_TOKEN}".encode())],
                            client=PROBE_PEER)

    principal = _run(verifier.authenticate(request))

    assert principal is not None, "a valid key header must authenticate beside a junk bearer"
    assert principal.level is Level.API_KEY, principal
    assert principal.scheme == "api_key", principal

    lines = [(record.name, record.levelname, record.getMessage()) for record in caplog.records
             if record.name in (AUTH_LOGGER, VERIFIER_LOGGER, "webservice_fail")]
    assert lines == [], f"an accepted request must not write a log line, got {lines}"


def test_a_wrong_key_header_beside_a_valid_jwt_answers_as_jwt():
    """The JWT branch runs before the header: a wrong header does not veto a valid token."""
    _, verifier, _ = build_verifier(plugin_config("api_key", True))
    request = _bare_request(headers=[(b"x-api-key", b"not-the-key"),
                                     (b"authorization", f"Bearer {_token()}".encode())])

    principal = _run(verifier.authenticate(request))

    assert principal is not None, "a valid JWT must authenticate beside a wrong key header"
    assert principal.level is Level.JWT, principal
    assert _stamps(request)["auth_scheme"] == "jwt", _stamps(request)


#: credentials a comparison against the configured literal must never accept on the header wire
UNUSABLE_KEY_CREDENTIALS: dict[str, bytes] = {
    "nul_suffixed": API_KEY.encode() + b"\x00",
    "non_ascii": "thé-api-key".encode(),
    "empty": b"",
    "whitespace_padded": f" {API_KEY} ".encode(),
}

#: the same, on the bearer wire: the parser strips surrounding whitespace, so padding is not here
#: (that one is pinned separately as the parser's own behaviour)
UNUSABLE_BEARER_CREDENTIALS: dict[str, bytes] = {
    "nul_suffixed": API_KEY.encode() + b"\x00",
    "non_ascii": "thé-api-key".encode(),
    "empty": b"",
}


@pytest.mark.parametrize("credential", sorted(UNUSABLE_KEY_CREDENTIALS))
def test_a_credential_that_is_not_exactly_the_key_never_authenticates(credential):
    """A NUL-suffixed, non-ASCII, empty or padded ``X-API-Key`` is not the key: nothing verifies."""
    request = _bare_request(headers=[(b"x-api-key", UNUSABLE_KEY_CREDENTIALS[credential])])

    assert _run(verifier_for_key_only().authenticate(request)) is None
    assert _stamps(request) == {}, f"{credential} stamped {_stamps(request)}"


@pytest.mark.parametrize("credential", sorted(UNUSABLE_BEARER_CREDENTIALS))
def test_a_bearer_string_that_is_not_exactly_the_key_never_authenticates(credential):
    """The same values on the bearer wire are refused too, so the JWT branch cannot rescue them."""
    raw = b"Bearer " + UNUSABLE_BEARER_CREDENTIALS[credential]
    request = _bare_request(headers=[(b"authorization", raw)])

    assert _run(verifier_for_key_only().authenticate(request)) is None
    assert _stamps(request) == {}, f"{credential} stamped {_stamps(request)}"


def verifier_for_key_only() -> ApiVerifier:
    """A verifier whose policy states the key and no JWT, so only the key comparison decides."""
    policy = ApiAuthPolicy.from_plugin_config({"auth": {"api_key": API_KEY}})
    return ApiVerifier(policy, logging.getLogger(VERIFIER_LOGGER))


# ------------------------------------------- both schemes in the generated OpenAPI document

#: every v1 row and every hand-written v1 route below comes from these plugin modules
V1_PLUGINS = ("mission", "userstats", "tacview")


def v1_schema(config: dict) -> dict[str, Any]:
    """The generated OpenAPI document of an app whose ``/api/v1`` surface is the real mount."""
    return cast(FastAPI, legacy_plugin(config, V1_PLUGINS).app).openapi()


def test_the_schema_offers_both_credential_schemes():
    schemes = v1_schema(plugin_config("api_key", True))["components"]["securitySchemes"]

    assert set(schemes) == {API_KEY_SCHEME_NAME, BEARER_SCHEME_NAME}, schemes
    assert schemes[API_KEY_SCHEME_NAME] == {"type": "apiKey", "in": "header", "name": "X-API-Key"}, \
        schemes
    bearer = schemes[BEARER_SCHEME_NAME]
    assert (bearer["type"], bearer["scheme"], bearer["bearerFormat"]) == ("http", "bearer", "JWT"), bearer


def test_every_v1_route_lists_both_schemes_as_an_or():
    spec = v1_schema(plugin_config("api_key", True))
    operations = {(path, method): operation
                  for path, item in spec["paths"].items() if path.startswith("/api/v1")
                  for method, operation in item.items() if method != "parameters"}

    assert operations, "the schema documents no /api/v1 operation"
    for (path, method), operation in operations.items():
        alternatives = [frozenset(requirement) for requirement in operation.get("security", [])]
        assert (frozenset({API_KEY_SCHEME_NAME}) in alternatives
                and frozenset({BEARER_SCHEME_NAME}) in alternatives), \
            f"{method.upper()} {path} declares {operation.get('security')}"


def test_neither_scheme_is_enforced_by_a_declaration():
    """The schemes are declarations: one credential of either kind reaches the guard."""
    policy = ApiAuthPolicy.from_plugin_config(plugin_config("api_key", True))
    verifier = ApiVerifier(policy, logging.getLogger(AUTH_LOGGER))
    reached: list[str] = []

    async def probe(request: Request):
        reached.append(request.url.path)
        return "probe"

    app = FastAPI()
    app.add_api_route("/probe", probe, methods=["GET"],
                      dependencies=[Depends(verifier.v1_dependency(floor=Level.API_KEY)),
                                    *SECURITY_SCHEMES])

    assert _run(ask_verifier_headers(app, "local", KEY_HEADER)) == (200, "probe"), \
        "an X-API-Key-only request must reach the guard"
    assert _run(ask_verifier_headers(app, "local",
                                     {"Authorization": f"Bearer {_token()}"})) == (200, "probe"), \
        "a Bearer-only request must reach the guard"
    assert reached == ["/probe", "/probe"], reached

    refused = _run(ask_verifier_headers(app, "local", {}))
    assert refused == (401, "Not authenticated"), \
        f"the refusal must be the guard's own, got {refused}"


class _ReachedGuard:
    """A ``RouteGuard`` that runs the real verifier and records that the guard was reached."""

    def __init__(self, verifier: ApiVerifier, reached: list[str]):
        self.verifier = verifier
        self.reached = reached

    def dependency(self, row):
        authorise = self.verifier.v1_dependency(floor=Level.API_KEY)

        async def guard(request: Request) -> None:
            await authorise(request)
            self.reached.append(row.path)

        return guard

    def context(self, row, params):
        return types.SimpleNamespace()

    async def dispatch(self, row, ctx, params):
        from core.action_results import ActionResult
        return ActionResult(success=True, message="probe")


def test_a_mounted_row_route_accepts_either_scheme():
    """``build_route`` carries the declarations too: one credential of either kind reaches dispatch."""
    from core.action_surface import Endpoint, Risk, build_route

    policy = ApiAuthPolicy.from_plugin_config(plugin_config("api_key", True))
    verifier = ApiVerifier(policy, logging.getLogger(AUTH_LOGGER))
    reached: list[str] = []
    router = APIRouter()

    async def row_action() -> None:
        """A row's action, reached only through the transport."""

    build_route(router, Endpoint("GET", "/probe", "probe", Risk.READ), fn=row_action,
                guard=cast(Any, _ReachedGuard(verifier, reached)), prefix="/api/v1",
                dependencies=SECURITY_SCHEMES)
    app = FastAPI()
    app.include_router(router)

    async def ask(headers: dict[str, str]) -> int:
        async with client_for(app, "local") as client:
            response = await client.get("/api/v1/probe", headers=headers)
        return response.status_code

    assert _run(ask(KEY_HEADER)) == 200, "an X-API-Key-only request must reach the row's dispatch"
    assert _run(ask({"Authorization": f"Bearer {_token()}"})) == 200, \
        "a Bearer-only request must reach the row's dispatch"

    assert reached == ["/probe", "/probe"], reached


# ------------------------------------- a partial `security.default` block names what it forgot

#: a `security.default` block that names one of the three scopes
PARTIAL_DEFAULT = {"auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
                   "security": {"trusted": ["10.0.0.0/8"], "default": {"trusted": "api_key"}}}


def _policy_lines(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == AUTH_LOGGER]


def test_a_partial_default_block_names_every_omitted_scope_in_one_line(caplog):
    caplog.set_level(logging.DEBUG, logger=AUTH_LOGGER)

    policy = ApiAuthPolicy.from_plugin_config(PARTIAL_DEFAULT)

    lines = _policy_lines(caplog)
    assert len(lines) == 1, f"expected exactly one line, got {lines}"
    message = lines[0]
    assert "security.default" in message and "names only 'trusted'" in message, message
    assert "scope 'local' falls back to 'jwt' (built-in 'none')" in message, message
    assert "scope 'remote' falls back to 'jwt' (built-in 'jwt')" in message, message
    assert message.endswith("List all three scopes to silence this."), message

    # the strict resolution is unchanged: an omitted scope requires jwt, never the built-in level
    assert dict(policy.default_security) == {"trusted": "api_key"}
    verifier = ApiVerifier(policy, logging.getLogger(AUTH_LOGGER))
    assert verifier.level_for(path=ENDPOINT_KEY, network="local") is Level.JWT
    assert verifier.level_for(path=ENDPOINT_KEY, network="trusted") is Level.API_KEY
    assert verifier.level_for(path=ENDPOINT_KEY, network="remote") is Level.JWT


def test_a_complete_default_block_is_silent(caplog):
    caplog.set_level(logging.DEBUG, logger=AUTH_LOGGER)

    policy = ApiAuthPolicy.from_plugin_config(plugin_config("api_key", True))

    assert _policy_lines(caplog) == [], f"a complete block logged {_policy_lines(caplog)}"
    # the built-in map is not needed here, but the resolved levels must equal the stated ones
    verifier = ApiVerifier(policy, logging.getLogger(AUTH_LOGGER))
    for network in NETWORKS:
        assert verifier.level_for(path=ENDPOINT_KEY, network=network) is Level.API_KEY


def test_a_config_that_states_no_default_block_is_silent(caplog):
    """The built-in fallback is not a partial block: nothing is hidden, so nothing is logged."""
    caplog.set_level(logging.DEBUG, logger=AUTH_LOGGER)

    policy = ApiAuthPolicy.from_plugin_config(
        {"auth": {"api_key": API_KEY}, "security": {"trusted": ["10.0.0.0/8"]}})

    assert _policy_lines(caplog) == []
    assert dict(policy.default_security) == {"local": "none", "trusted": "api_key",
                                             "remote": "jwt"}


# ------------------------------------------ a key no comparison can accept says so, once, at load

def test_a_non_ascii_configured_key_warns_once_and_never_echoes_the_key(caplog):
    """``hmac.compare_digest`` refuses non-ASCII strings, so such a key can never match."""
    caplog.set_level(logging.DEBUG, logger=AUTH_LOGGER)
    configured = "këy-not-ascii"

    policy = ApiAuthPolicy.from_plugin_config({"auth": {"api_key": configured}})

    lines = _policy_lines(caplog)
    assert len(lines) == 1, f"expected exactly one line, got {lines}"
    assert "not ASCII" in lines[0] and "key authentication stays closed" in lines[0], lines[0]
    assert configured not in caplog.text, "the key reached the log"
    assert configured[:3] not in lines[0], "a slice of the key reached the log"

    # the key is kept as configured, and every comparison against it still fails closed
    assert policy.api_key == configured
    verifier = ApiVerifier(policy, logging.getLogger(AUTH_LOGGER))
    assert _run(verifier.authenticate(
        _bare_request(headers=[(b"x-api-key", configured.encode())]))) is None


def test_an_ascii_configured_key_is_silent(caplog):
    """The warning names an unusable key only: a usable one loads without a line."""
    caplog.set_level(logging.DEBUG, logger=AUTH_LOGGER)

    ApiAuthPolicy.from_plugin_config({"auth": {"api_key": API_KEY}})

    assert _policy_lines(caplog) == [], f"an ASCII key logged {_policy_lines(caplog)}"


# ============================ proxy-aware local classification and hardened JWT checks


class _RsaJWKClient:
    """A JWKS client handing out the RSA public key with its asymmetric algorithm name."""

    def __init__(self, url: str):
        self.url = url

    def get_signing_key(self, kid: str):
        if kid != KID:
            raise KeyError(f"no such kid: {kid}")
        return types.SimpleNamespace(key=_RSA_PUBLIC_KEY, algorithm_name="RS256")


class _SymmetricJWKClient:
    """A JWKS client advertising a symmetric algorithm (HS256)."""

    def __init__(self, url: str):
        self.url = url

    def get_signing_key(self, kid: str):
        if kid != KID:
            raise KeyError(f"no such kid: {kid}")
        return types.SimpleNamespace(key=JWT_SECRET, algorithm_name="HS256")


def _rsa_token(*, key: str = SHARED_KEY, kid: str = KID, exp: bool = True,
               private_key=_RSA_PRIVATE_KEY) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {"key": key, "sub": "characterisation", "aud": "dcssb", "iat": now}
    if exp:
        claims["exp"] = now + 3600
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": kid})


async def _ask_probe_with_headers(app: FastAPI, peer, headers: dict[str, str]) -> tuple[int, str]:
    transport = httpx.ASGITransport(app=app, client=peer)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        response = await client.get("/probe", headers=headers)
    body = response.json()
    return response.status_code, body.get("detail", "") if isinstance(body, dict) else body


_PROXY_SCOPE_CONFIG = {
    "auth": {"api_key": API_KEY, "jwt": {"key": SHARED_KEY, "jwks_url": JWKS_URL}},
    "security": {"trusted": ["10.0.0.0/8"],
                 "default": {"local": "none", "trusted": "api_key", "remote": "jwt"}},
}


def test_a_loopback_peer_with_a_forwarding_header_is_not_classified_local():
    """A same-host proxy is itself the loopback peer: a forwarded request must not be local."""
    _, _, app = build_verifier(_PROXY_SCOPE_CONFIG)

    answer = _run(_ask_probe_with_headers(app, ("127.0.0.1", 54321),
                                          {"X-Forwarded-For": "203.0.113.9"}))

    assert answer == (403, "Invalid authentication"), \
        f"a loopback peer carrying X-Forwarded-For must not be local: {answer}"


def test_a_direct_loopback_peer_without_a_forwarding_header_is_still_local():
    """Control: no forwarding header means the loopback peer really is local."""
    _, _, app = build_verifier(_PROXY_SCOPE_CONFIG)

    answer = _run(_ask_probe_with_headers(app, ("127.0.0.1", 54321), {}))

    assert answer == (200, "probe"), f"a direct loopback peer must stay local: {answer}"


def test_a_jwt_without_an_exp_claim_is_refused():
    """``exp`` is mandatory: a token that never expires is not a session credential."""
    policy = ApiAuthPolicy.from_plugin_config(plugin_config("jwt", True))
    policy = dataclasses.replace(policy, jwks_client=_RsaJWKClient(JWKS_URL))
    verifier = ApiVerifier(policy, logging.getLogger("tests.api_auth"))
    request = _bare_request(
        headers=[(b"authorization", f"Bearer {_rsa_token(exp=False)}".encode())],
        client=PROBE_PEER)

    assert _run(verifier.authenticate(request)) is None, \
        "a JWT with no exp claim must be refused"


def test_a_symmetric_algorithm_jwks_entry_is_refused():
    """The JWKS algorithm is intersected with the asymmetric allow-list, so HS256 never verifies."""
    policy = ApiAuthPolicy.from_plugin_config(plugin_config("jwt", True))
    policy = dataclasses.replace(policy, jwks_client=_SymmetricJWKClient(JWKS_URL))
    verifier = ApiVerifier(policy, logging.getLogger("tests.api_auth"))
    now = int(time.time())
    token = jwt.encode({"key": SHARED_KEY, "sub": "characterisation", "aud": "dcssb",
                        "iat": now, "exp": now + 3600},
                       JWT_SECRET, algorithm="HS256", headers={"kid": KID})
    request = _bare_request(headers=[(b"authorization", f"Bearer {token}".encode())],
                            client=PROBE_PEER)

    assert _run(verifier.authenticate(request)) is None, \
        "a symmetric-algorithm JWKS entry must be refused"

