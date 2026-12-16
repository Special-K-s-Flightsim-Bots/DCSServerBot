"""A stored CSRF entry that is not a non-empty string is not a token, and never personalises a pass.

Two guards: ``session.get_csrf_token`` treats a stored list with no usable entry as absent and mints,
and ``pages/live.shared_render_for`` skips the substitution when the pass's rendered token is empty.
Without them a stored ``""`` would return ``""`` to every render, and a shared pass carrying it would
substitute ``replace("", own)`` — interleaving the token between every character of the state panel —
while a stored non-str would make that replace raise on every tick.

Driven through the real stream and the real substitution, not through the helpers alone.
"""
from __future__ import annotations

import pytest
from starlette.requests import Request

from services.webservice import session as session_module
from services.webservice.pages import live as live_page

# the stream harness: a real application, a real-shaped fleet, a stub identity, a scripted clock
from test_webui_write_pause import (  # noqa: F401  (fixtures are used by name)
    build, clean_registry, config_dir, server,
)
from test_webui_write_server_actions import fleet  # noqa: F401
from test_webui_live_shared_render import (  # noqa: F401
    REFRESH, STREAM, _Clock, _app, _csrf, _drive, _request, _targets,
)


def _stored_session_request(stored, *, app=None) -> Request:
    """A stream-path Request whose session already holds *stored* under the CSRF key."""
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "https",
        "path": STREAM, "raw_path": STREAM.encode(), "query_string": b"", "root_path": "",
        "app": app, "session": {session_module._SESSION_KEY: stored},
        "headers": [], "client": ("127.0.0.1", 51234), "server": ("testserver", 443),
    }
    return Request(scope)


# ------------------------------------------------ 1. a stored empty entry is replaced by a minted one

@pytest.mark.asyncio
async def test_an_empty_stored_token_is_minted_over_and_the_state_panel_stays_intact(
        config_dir, clean_registry, monkeypatch):
    """``[""]`` yields a real token, and the pass rendered under it is not shredded.

    Red: ``get_csrf_token`` answered ``""``, the state panel carried ``value=""`` and the session's
    own token was nowhere on the wire.
    """
    clock = _Clock()
    app, _cluster = _app(config_dir, monkeypatch, clock)
    request = _stored_session_request([""], app=app)

    frames = await _drive(app, [request], clock, ticks=0, shared=True)
    state = _targets(frames[0][0])[live_page.STATE_TARGET]

    token = session_module.get_csrf_token(request)
    assert isinstance(token, str) and token, f"a stored '' must not answer as a token: {token!r}"

    # the token reaches the connection exactly where a control carries it — once, whole
    assert _csrf(state) == {token}, _csrf(state)
    # and the markup is the pass's own, byte for byte: nothing was interleaved into it
    assert state == (await live_page.render_for(request)())[live_page.STATE_TARGET]
    assert state.count('name="_csrf_token"') >= 1, "the state panel lost its controls"
    assert state.count(token) == state.count(f'value="{token}"'), "the token was interleaved"


# ------------------------------------ 2. a pass rendered with an empty token is not personalised

class _TokenlessPass:
    """A shared pass whose rendered token is empty — what a stored ``""`` used to produce.

    Renders the real pass once, then blanks every control's token value and answers it with ``""``
    as the token it was rendered with.
    """

    def __init__(self):
        self.rendered: dict[str, str] = {}

    async def frames(self, key, render):
        frames, token = await render()
        stripped = dict(frames)
        if live_page.STATE_TARGET in stripped:
            stripped[live_page.STATE_TARGET] = stripped[live_page.STATE_TARGET].replace(
                f'value="{token}"', 'value=""')
        self.rendered = stripped
        return stripped, ""


@pytest.mark.asyncio
async def test_an_empty_rendered_token_is_not_substituted(config_dir, clean_registry, monkeypatch):
    """``replace("", own)`` must never run: the fragment is handed back as the pass produced it.

    Red: the empty rendered token differed from the connection's own, so the substitution ran and
    the token was inserted between every character of the state panel.
    """
    app, _cluster = _app(config_dir, monkeypatch, _Clock())
    request = _request(app, "token-alpha")
    stub = _TokenlessPass()
    app.state.webui_live_shared = stub

    state = (await live_page.shared_render_for(request)())[live_page.STATE_TARGET]

    assert state == stub.rendered[live_page.STATE_TARGET], "the substitution ran on an empty token"
    assert "token-alpha" not in state, "the connection's token was interleaved into the fragment"
    assert state.count('name="_csrf_token"') >= 1, "the state panel lost its controls"


# ----------------------------------------------- 3. a stored non-str entry answers a str token

@pytest.mark.asyncio
async def test_a_non_str_stored_token_does_not_raise_and_answers_a_str_token():
    """An ``int`` in the stored list is not a token: it is minted over, never returned or compared."""
    request = _stored_session_request([12345])

    token = session_module.get_csrf_token(request)
    assert isinstance(token, str), f"a stored int must not answer as a token: {token!r}"
    assert token, "a stored int must not answer as an empty token"
    assert token != 12345

    # what was minted is what the session now validates
    assert session_module.validate_csrf_token(request, token)
    assert not session_module.validate_csrf_token(request, "12345")