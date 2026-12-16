"""One render pass per tick, shared by every connection of a view — and every connection still gets it.

The cost these pins answer: a live connection re-rendered the whole fragment set (state panel, pill
strip, log panel, load chart) on every tick and only then hashed it, so N watching browsers cost N
Jinja passes of every panel every couple of seconds although the markup of a tick is the same for
all of them. The pass is now shared per VIEW (``pages/live.SharedFragments``, keyed by
``pages/live.render_key``) and personalised per connection — its own CSRF token, its own one-shot
notice — so the number of passes follows ticks and distinct views, never connections.

Driven through the real generator with a stub cluster, a stub identity, a scripted tick clock and a
counting template environment. What is asserted is the number of TEMPLATE renders: the state panel
is rendered exactly once per pass, so its count IS the pass count.

Section 3 pins the IDENTITY boundary of that sharing: two different identities never share a pass,
a connection whose scope narrows mid-stream is re-rendered under its new key, and every component
of ``render_key`` is exercised by a pair of identities that differ in that component alone.
"""
from __future__ import annotations

import json
import re

import pytest
from starlette.requests import Request

from conftest import stub_identity

from services.webservice import i18n, permissions
from services.webservice import session as session_module
from services.webservice.pages import actions as actions_page
from services.webservice.pages import live as live_page
from services.webservice.scope import Scope

# the write harness: a real application (templates, the local backend, the action registry) over a
# stub cluster. The row controls are what put a CSRF token in the state panel, and that is the only
# per-session byte of the markup a shared pass has to personalise.
from test_webui_write_pause import (  # noqa: F401  (fixtures are used by name)
    build, clean_registry, config_dir, server,
)
from test_webui_write_server_actions import fleet

STREAM = live_page.DASHBOARD_STREAM_PATH
REFRESH = 2.0

#: the connection count the pins drive. Well inside the stream cap (16), and 8 is enough to make
#: "once per client" and "once per tick" two unmistakably different numbers.
CONNECTIONS = 8


# --------------------------------------------------------------------------------- the harness

class _Counter:
    """Template renders, by template name — one count per ``get_template(name).render(..)``."""

    def __init__(self):
        self.renders: dict[str, int] = {}

    def count(self, name: str) -> None:
        self.renders[name] = self.renders.get(name, 0) + 1

    @property
    def total(self) -> int:
        return sum(self.renders.values())

    @property
    def passes(self) -> int:
        """The fragment passes: one state panel is rendered per pass, and nowhere else."""
        return self.renders.get(live_page.STATE_TEMPLATE, 0)


class _CountingTemplate:
    def __init__(self, template, name: str, counter: _Counter):
        self._template = template
        self._name = name
        self._counter = counter

    def render(self, *args, **kwargs):
        self._counter.count(self._name)
        return self._template.render(*args, **kwargs)

    def __getattr__(self, item):
        return getattr(self._template, item)


class _CountingEnvironment:
    """The page's own Jinja environment, with every render counted."""

    def __init__(self, inner, counter: _Counter):
        self._inner = inner
        self._counter = counter

    def get_template(self, name):
        return _CountingTemplate(self._inner.get_template(name), name, self._counter)

    def __getattr__(self, item):
        return getattr(self._inner, item)


def _count(monkeypatch) -> _Counter:
    """Count the renders of the page's partials, through the one seam they are fetched from."""
    counter = _Counter()
    real = live_page._environment
    monkeypatch.setattr(live_page, "_environment",
                        lambda request: _CountingEnvironment(real(request), counter))
    return counter


class _Clock:
    """The tick clock of the shared pass. Advanced by the test, so no wall clock is involved."""

    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def tick(self) -> None:
        self.now += REFRESH


def _request(app, token: str, *, query: str = "", notice=None,
             cookie: str | None = None) -> Request:
    """The Request an EventSource would make: the stream path, its query, and ONE session."""
    session = {session_module._SESSION_KEY: [token]}
    if notice is not None:
        session[actions_page.NOTICE_KEY] = notice
    headers = [] if cookie is None else [(b"cookie", cookie.encode())]
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "https",
        "path": STREAM, "raw_path": STREAM.encode(), "query_string": query.encode(),
        "root_path": "", "app": app, "session": session,
        "headers": headers, "client": ("127.0.0.1", 51234), "server": ("testserver", 443),
    }
    return Request(scope)


class _Stop(Exception):
    """Raised by a scripted sleep to end a generator the test has finished driving."""


def _sleep_after(ticks: int):
    state = {"n": 0}

    async def sleep(_seconds):
        if state["n"] >= ticks:
            raise _Stop()
        state["n"] += 1

    return sleep


def _stream(app, request, *, ticks: int, shared: bool):
    renderer = live_page.shared_render_for if shared else live_page.render_for
    return live_page.stream_frames(
        render=renderer(request),
        config=live_page.LiveConfig(refresh_seconds=REFRESH, stream_clients=16),
        registry=live_page.LiveRegistry(16), sleep=_sleep_after(ticks))


async def _drive(app, requests, clock: _Clock, *, ticks: int, shared: bool,
                 act=None) -> list[list[str]]:
    """Every connection snapshots, then performs *ticks* ticks in lockstep, one clock advance each.

    A tick that sends NOTHING ends the generator instead of answering, which is the stream's own
    shape (it only ever yields when something changed): the connection's list is simply that much
    shorter, and its length is the number of frames it received.
    """
    generators = [_stream(app, request, ticks=ticks, shared=shared) for request in requests]
    try:
        out = [[await anext(generator)] for generator in generators]
        for _ in range(ticks):
            clock.tick()
            if act is not None:
                act()
            for index, generator in enumerate(generators):
                try:
                    out[index].append(await anext(generator))
                except _Stop:
                    pass
        return out
    finally:
        for generator in generators:
            await generator.aclose()


def _event(frame: str) -> str:
    return frame.split("\n", 1)[0].removeprefix("event: ")


def _targets(frame: str) -> dict[str, str]:
    """The targets a frame carries. A heartbeat frame carries none."""
    if "data: " not in frame:
        return {}
    return json.loads(frame.split("data: ", 1)[1].strip())["targets"]


def _csrf(html: str) -> set[str]:
    return set(re.findall(r'name="_csrf_token" value="([^"]+)"', html))


def _app(config_dir, monkeypatch, clock: _Clock):
    """A real application with a real-shaped fleet, a stubbed identity and a scripted clock."""
    cluster = fleet()
    app = build(config_dir, cluster)
    stub_identity({"Admin"})
    app.state.webui_live_shared = live_page.SharedFragments(REFRESH, monotonic=clock)
    return app, cluster


def _tokens(count: int = CONNECTIONS) -> list[str]:
    """Two sessions watching the same view: the shared pass must serve both of them."""
    return ["token-alpha" if index % 2 == 0 else "token-beta" for index in range(count)]


# --------------------------------------------------- 1. the pass follows TICKS, not connections

@pytest.mark.asyncio
async def test_one_unchanged_tick_renders_the_pass_once_however_many_browsers_watch(
        config_dir, clean_registry, monkeypatch):
    """Eight connections, one unchanged tick: ONE pass, not eight.

    The measurement is the same generator both ways — only the renderer differs — so the two
    numbers are the cost of the change and nothing else.
    """
    app, _cluster = _app(config_dir, monkeypatch, _Clock())
    requests = [_request(app, token) for token in _tokens()]

    per_connection = _count(monkeypatch)
    await _drive(app, requests, _Clock(), ticks=1, shared=False)
    before_passes, before_renders = per_connection.passes, per_connection.total

    clock = _Clock()
    cache = live_page.SharedFragments(REFRESH, monotonic=clock)
    app.state.webui_live_shared = cache
    shared = _count(monkeypatch)
    frames = await _drive(app, requests, clock, ticks=1, shared=True)

    # the wire is unchanged: every connection got its own full snapshot, and nothing else
    for connection in frames:
        assert len(connection) == 1, connection
        assert _event(connection[0]) == live_page.SNAPSHOT_EVENT
        assert set(_targets(connection[0])) == {live_page.STATE_TARGET, live_page.PILLS_TARGET,
                                                live_page.LOG_TARGET}

    # one view (both sessions render the same one), whatever the connection count
    assert cache.views == 1, cache.views

    # RED: one pass per connection per frame — 8 snapshots + 8 ticks.
    assert before_passes == 2 * CONNECTIONS, before_passes
    # GREEN: one pass for the snapshots, one for the tick.
    assert shared.passes == 2, shared.renders
    assert shared.total < before_renders, shared.renders
    print(f"fragment passes for {CONNECTIONS} connections (before): {before_passes} "
          f"({before_renders} template renders) — shared (after): {shared.passes} "
          f"({shared.total} template renders)")


@pytest.mark.asyncio
async def test_the_shared_pass_is_byte_identical_to_a_pass_of_the_connection_own(
        config_dir, clean_registry, monkeypatch):
    """What a connection receives is what a pass of its OWN would have produced, to the byte.

    The state panel carries the session's CSRF token, so a shared pass may not carry another
    session's — and it must not leak the trigger's token either. Compared against ``render_for``,
    the per-connection renderer, on the same request.
    """
    clock = _Clock()
    app, _cluster = _app(config_dir, monkeypatch, clock)
    alpha, beta = _request(app, "token-alpha"), _request(app, "token-beta")

    frames = await _drive(app, [alpha, beta], clock, ticks=0, shared=True)
    for index, request in enumerate((alpha, beta)):
        expected = await live_page.render_for(request)()
        assert _targets(frames[index][0]) == expected, \
            "the shared pass is not byte identical to a pass of this connection's own"

    alpha_state = _targets(frames[0][0])[live_page.STATE_TARGET]
    beta_state = _targets(frames[1][0])[live_page.STATE_TARGET]
    assert _csrf(alpha_state) == {"token-alpha"}, _csrf(alpha_state)
    assert _csrf(beta_state) == {"token-beta"}, _csrf(beta_state)
    assert alpha_state != beta_state, "the two sessions must still receive their own token"


@pytest.mark.asyncio
async def test_a_state_change_reaches_every_connected_client(config_dir, clean_registry, monkeypatch):
    """The saving is a CPU saving: when the state really moves, EVERY connection is told."""
    clock = _Clock()
    app, cluster = _app(config_dir, monkeypatch, clock)
    requests = [_request(app, token) for token in _tokens()]
    newcomer = server("Sunday Ops")

    frames = await _drive(app, requests, clock, ticks=1, shared=True,
                          act=lambda: cluster.servers.append(newcomer))

    for index, connection in enumerate(frames):
        assert len(connection) == 2, (index, [frame[:60] for frame in connection])
        assert _event(connection[1]) == live_page.STATE_EVENT, (index, connection[1][:120])
        targets = _targets(connection[1])
        assert live_page.STATE_TARGET in targets, index
        assert "Sunday Ops" in targets[live_page.STATE_TARGET], index


@pytest.mark.asyncio
async def test_the_one_shot_notice_stays_with_its_own_session(config_dir, clean_registry,
                                                             monkeypatch):
    """A notice is the outcome of THIS session's write: a shared pass must never carry it.

    It is rendered per connection, only when that connection has one to show, so the connection
    with the notice gets it and the one without is untouched by it.
    """
    clock = _Clock()
    app, _cluster = _app(config_dir, monkeypatch, clock)
    plain = _request(app, "token-alpha")
    with_notice = _request(app, "token-beta", notice={"message": "SRS-1 started."})

    frames = await _drive(app, [plain, with_notice], clock, ticks=1, shared=True)

    assert live_page.NOTICE_TARGET in _targets(frames[1][0]), _targets(frames[1][0]).keys()
    assert "SRS-1 started." in _targets(frames[1][0])[live_page.NOTICE_TARGET]
    assert live_page.NOTICE_TARGET not in _targets(frames[0][0]), \
        "a shared pass leaked another session's notice"
    # the notice is shown ONCE: the next tick carries neither the notice nor a change
    assert len(frames[1]) == 1, [frame[:60] for frame in frames[1]]
    assert len(frames[0]) == 1, [frame[:60] for frame in frames[0]]


# ------------------------------------------------- 2. the production stream draws on the shared pass

@pytest.mark.asyncio
async def test_the_stream_endpoint_draws_on_the_shared_pass(config_dir, clean_registry, monkeypatch):
    """The wiring: ``event_stream`` renders through the shared pass, not per connection.

    Driven through the REAL generator factory (the route's own), so a change that left
    ``event_stream`` on ``render_for`` would show up here as one pass per connection.
    """
    app, _cluster = _app(config_dir, monkeypatch, _Clock())
    counter = _count(monkeypatch)

    for token in ("token-alpha", "token-beta", "token-alpha"):
        frames = live_page.event_stream(_request(app, token))
        first = await anext(frames)
        await frames.aclose()
        assert _event(first) == live_page.SNAPSHOT_EVENT, first[:80]
        assert live_page.STATE_TARGET in _targets(first)

    assert counter.passes == 1, counter.renders


# --------------------------------------- 3. the identity boundary: two identities, two passes
#
# The pins above drive ONE identity (``stub_identity({"Admin"})``) and vary only the session
# token, so they cannot tell a complete share key from one with a component missing: every one of
# them stays green while two identities leak each other's markup through a shared pass. These pins
# drive DIFFERENT identities, and one of them walks the key component by component.

def _token_of(request) -> str:
    """The session token a request carries — what the identity map below is asked with."""
    return request.session[session_module._SESSION_KEY][0]


def _identities(mapping: dict[str, dict]) -> None:
    """Install PER-SESSION identities: roles, scope and the manager flag, resolved per request.

    ``stub_identity`` answers the same identity for every request in the process, which cannot
    express two different ones. These three resolvers read the request's own session instead, so
    two connections of one test ARE two identities — and an entry is mutable, so a test can change
    one identity's scope between ticks (the resolvers run on every tick, never once per
    connection). The autouse ``clean_capability_state`` fixture clears all three afterwards.
    """
    permissions.set_role_resolver(lambda request: set(mapping[_token_of(request)]["roles"]))
    permissions.set_scope_resolver(lambda request: mapping[_token_of(request)]["scope"])
    permissions.set_manager_resolver(
        lambda request: bool(mapping[_token_of(request)].get("manager", False)))


def _identity(roles=("Admin",), *, scope=None, manager=False) -> dict:
    """One identity: its role names, its scope, and whether it manages a server."""
    return {"roles": set(roles), "scope": scope if scope is not None else Scope.everything(),
            "manager": manager}


def _side(spec: dict) -> dict:
    """A matrix side: its own overrides over the default identity, plus its cookie and query."""
    side = _identity(spec.get("roles", ("Admin",)),
                     scope=spec.get("scope"), manager=spec.get("manager", False))
    side["cookie"] = spec.get("cookie")
    side["query"] = spec.get("query", "")
    return side


@pytest.mark.asyncio
async def test_two_identities_never_share_a_render_pass(config_dir, clean_registry, monkeypatch):
    """An Admin and a manager, one tick, one cache: TWO passes, and each renders only its own scope.

    The two connections differ in everything the key is made of — roles, the scope's flags and its
    tokens, the manager flag — so a key that dropped any of them would hand one of them the other's
    markup. What is asserted is exactly that boundary: two views in the cache, two different state
    panels, and neither panel holding a server the other identity's scope keeps out.
    """
    clock = _Clock()
    app, _cluster = _app(config_dir, monkeypatch, clock)
    _identities({
        "token-admin": _identity({"Admin"}),
        "token-manager": _identity({"Manager"},
                                   scope=Scope.restricted({"Host A"}, declared=True),
                                   manager=True),
    })
    admin = _request(app, "token-admin")
    manager = _request(app, "token-manager")
    cache = app.state.webui_live_shared

    assert live_page.render_key(admin) != live_page.render_key(manager), \
        "two identities resolved the same share key"

    frames = await _drive(app, [admin, manager], clock, ticks=1, shared=True)

    assert cache.views == 2, "the two identities were served ONE render pass"

    admin_targets, manager_targets = _targets(frames[0][0]), _targets(frames[1][0])
    admin_state = admin_targets[live_page.STATE_TARGET]
    manager_state = manager_targets[live_page.STATE_TARGET]
    assert admin_state != manager_state, \
        "the admin and the manager received the same state panel"

    # each panel carries exactly the servers its own scope allows: SRS-1 is Host A's, SRS-B Host B's
    assert "SRS-1" in admin_state and "SRS-B" in admin_state
    assert "SRS-1" in manager_state
    assert "SRS-B" not in manager_state, \
        "a pass rendered for one identity's scope was served to another identity"

    # the log is Admin-only, and that decision is part of the pass too
    assert live_page.LOG_TARGET in admin_targets
    assert live_page.LOG_TARGET not in manager_targets, \
        "the manager was served a pass that carried the log an Admin alone may read"


@pytest.mark.asyncio
async def test_a_scope_that_narrows_mid_stream_is_rendered_under_its_new_key(
        config_dir, clean_registry, monkeypatch):
    """One connection, two ticks, and its scope narrows in between: the second tick is a NEW pass.

    A key resolved once per CONNECTION would keep serving the pass rendered for the identity this
    connection no longer is — the wide one, with the servers it just lost the right to see. The key
    is resolved per tick, so the narrowing lands on the very next one: the connection is re-rendered
    and the frame it receives holds only what its new scope allows.
    """
    clock = _Clock()
    app, _cluster = _app(config_dir, monkeypatch, clock)
    identity = _identity({"Manager"}, manager=True)          # unrestricted to begin with
    _identities({"token-alpha": identity})
    request = _request(app, "token-alpha")
    cache = app.state.webui_live_shared

    before = live_page.render_key(request)

    def narrow():
        identity["scope"] = Scope.restricted({"Host A"}, declared=True)

    frames = await _drive(app, [request], clock, ticks=2, shared=True, act=narrow)

    snapshot, remainder = frames[0][0], frames[0][1:]
    assert "SRS-B" in _targets(snapshot)[live_page.STATE_TARGET], \
        "the unrestricted snapshot must show both servers"

    # served the pass of the identity it no longer is => nothing changed => no frame at all
    assert len(remainder) == 1, [frame[:60] for frame in remainder]
    narrowed = _targets(remainder[0])[live_page.STATE_TARGET]
    assert "SRS-1" in narrowed
    assert "SRS-B" not in narrowed, \
        "the connection kept the pass rendered for the scope it no longer holds"

    after = live_page.render_key(request)
    assert after != before, "the narrowed scope resolved the key the connection already held"
    assert cache.views == 1, cache.views


#: One pair of identities per component of ``render_key``: the two sides differ in EXACTLY that
#: component, so a key that dropped it cannot tell them apart and serves one identity's pass to the
#: other. ``log_level`` is not a row of its own — the only input it reads is the query string, so a
#: pair differing in ``level`` would differ in two components and prove neither.
_KEY_MATRIX = [
    ("roles",
     {"roles": {"Admin"}},
     {"roles": {"Manager"}}),
    ("manages_console",
     {"manager": False},
     {"manager": True}),
    ("scope_resolved",
     {"scope": Scope.unresolved()},
     {"scope": Scope.restricted(())}),
    ("scope_unrestricted",
     {"scope": Scope.everything()},
     {"scope": Scope.restricted(())}),
    ("scope_declared",
     {"scope": Scope.restricted({"Host A"})},
     {"scope": Scope.restricted({"Host A"}, declared=True)}),
    ("scope_cluster_default",
     {"scope": Scope.restricted({"Host A"})},
     {"scope": Scope.cluster({"Host A"})}),
    ("scope_tokens",
     {"scope": Scope.restricted({"Host A"})},
     {"scope": Scope.restricted({"Host B"})}),
    ("language",
     {"cookie": f"{i18n.COOKIE_NAME}=de"},
     {"cookie": None}),
    ("query",
     {"query": ""},
     {"query": "?sort=players"}),
]


@pytest.mark.parametrize("label, left, right", _KEY_MATRIX, ids=[row[0] for row in _KEY_MATRIX])
@pytest.mark.asyncio
async def test_the_pass_key_separates_every_component_of_an_identity(
        label, left, right, config_dir, clean_registry, monkeypatch):
    """Every component of the key, one pair at a time: each pair must cost TWO views, never one.

    The third connection is the control: it holds the LEFT identity again, and it must NOT add a
    view — otherwise the two views could be an artefact of the connection count rather than of the
    identity.
    """
    if label == "language":
        assert "de" in i18n.selectable_languages(), "the language pair needs a second catalog"

    clock = _Clock()
    app, _cluster = _app(config_dir, monkeypatch, clock)
    identities = {"token-left": _side(left), "token-right": _side(right),
                  "token-alike": _side(left)}
    _identities(identities)
    requests = [_request(app, token, query=identities[token]["query"],
                        cookie=identities[token]["cookie"])
                for token in ("token-left", "token-right", "token-alike")]
    cache = app.state.webui_live_shared

    # the fixture is a SINGLE-component pair: exactly one position of the key separates the two
    left_key, right_key = live_page.render_key(requests[0]), live_page.render_key(requests[1])
    assert left_key != right_key, f"{label}: the share key does not separate the pair"
    assert sum(left_key[index] != right_key[index] for index in range(len(left_key))) == 1, \
        f"{label}: the pair differs in more than one key component"

    await _drive(app, requests, clock, ticks=1, shared=True)

    assert cache.views == 2, \
        f"{label}: {cache.views} view(s) for two identities and three connections"

