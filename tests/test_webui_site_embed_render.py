"""A framed document: the ``?embed=1`` render, its gate, and the ``frame-ancestors`` header.

WHAT THIS SUITE PINS
--------------------
* ``?embed=1`` on a page the site serves renders the SAME page with the top bar, the menu, the
  footer and the sign-in chip gone, and the body marked ``embed``;
* the value is tolerant: absent, ``0`` or a typo is the normal page, and no value is ever the
  framework's ``422``;
* a site that declares no ``embed:`` block ignores the flag entirely;
* the gate, driven through the ROUTES: ``/me`` and a squadron door answer the site's not-found
  document at ``404`` under embed — never a ``403``, which would confirm the object exists;
* the ``Content-Security-Policy`` value on a site WITH origins, a site WITHOUT, and an embed page,
  and the fact that ``X-Frame-Options`` is never sent;
* THE PREFIX SURFACE: every answer under a served site's prefix carries that site's header — the
  framework's own 405 and 404 and the JSON siblings — and the gate is decided from the PATH, so a
  GET on the POST-only withdraw door is the site's not-found document, never the framework's 405;
* the guard survives two live rebuilds without being installed twice;
* the sheet's ``.embed`` rules exist and read tokens only, and the height message is in the embed
  document and nowhere else.

A real browser drawing the iframe is NOT pinned here — that is the client widget's harness.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from conftest import asgi_client
from services.webservice import site_pages
from test_webui_site_overview import (  # noqa: F401 - fixtures imported on purpose
    SERVERS_YAML, build, bus, config_dir, site_config,
)

REPO = Path(__file__).resolve().parent.parent
SITE_CSS = REPO / "services" / "webservice" / "static" / "site.css"
SITE_LIVE = REPO / "services" / "webservice" / "static" / "site-live.js"
SITE_BASE = REPO / "services" / "webservice" / "templates" / "site_base.html"

#: the origins the framed site declares, in the order the operator wrote them.
ORIGINS = ("https://5thguards.example", "http://localhost:8000")


def embed_config():
    """The two-site config with the group's site allowed to be framed by :data:`ORIGINS`."""
    return site_config(group1={"embed": {"origins": list(ORIGINS)},
                               "nav": ["overview", "leaderboard", "servers", "players",
                                       "squadrons"]})


def get(app, path: str, **kwargs):
    """One GET through the real application, in process."""

    async def run():
        async with asgi_client(app) as client:
            return await client.get(path, **kwargs)

    return asyncio.run(run())


def post(app, path: str, **kwargs):
    """One POST through the real application, in process."""

    async def run():
        async with asgi_client(app) as client:
            return await client.post(path, **kwargs)

    return asyncio.run(run())


def csp(response) -> str:
    """The ``frame-ancestors`` value the response carries."""
    return response.headers["content-security-policy"]


# ------------------------------------------------------------------ the chrome-less document


def test_embed_renders_the_same_page_without_its_chrome(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    response = get(app, "/group1?embed=1")

    assert response.status_code == 200
    markup = response.text
    assert '<header class="top"' not in markup, "the top bar is still in the framed document"
    assert '<footer class="foot"' not in markup, "the footer is still in the framed document"
    assert 'class="nav"' not in markup, "the menu is still in the framed document"
    assert "<body class=\"embed\">" in markup, "the body is not marked as a framed document"
    # the page itself is untouched: it is the overview's own document
    assert "5th Guards" in markup


def test_the_same_page_without_the_flag_keeps_its_chrome(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    markup = get(app, "/group1").text

    assert '<header class="top"' in markup
    assert '<footer class="foot"' in markup
    assert "class=\"embed\"" not in markup


@pytest.mark.parametrize("value", ["0", "", "true", "yes", "garbage", "2", " 1 2 "])
def test_every_other_value_is_the_normal_page(config_dir, bus, value):
    """Tolerance: the flag is read from the query directly, so no value can be a ``422``."""
    app, _ = build(config_dir, embed_config())

    response = get(app, f"/group1?embed={value}")

    assert response.status_code == 200
    assert '<header class="top"' in response.text, f"embed={value!r} dropped the chrome"


def test_a_site_without_the_embed_block_ignores_the_flag(config_dir, bus):
    """The flag is a request for a framed copy; a site that declares no framer answers normally."""
    app, _ = build(config_dir, site_config())

    response = get(app, "/?embed=1")

    assert response.status_code == 200
    assert '<header class="top"' in response.text
    assert "class=\"embed\"" not in response.text


# --------------------------------------------------------------------------- the gate, by route


def test_the_own_page_is_refused_under_embed(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    response = get(app, f"/group1{site_pages.ME_PATH}?embed=1")

    assert response.status_code == 404, "a private page under embed answers the site's not-found page"
    assert "Page not found" in response.text
    assert '<header class="top"' not in response.text


def test_the_own_page_still_answers_without_the_flag(config_dir, bus):
    """The gate is the FRAME's rule, not a new refusal for a visitor who opens the page."""
    app, _ = build(config_dir, embed_config())

    response = get(app, f"/group1{site_pages.ME_PATH}")

    assert response.status_code == 200
    assert "Page not found" not in response.text


def test_a_root_site_is_gated_at_its_own_address(config_dir, bus):
    """One rule serves both: the root site's prefix is empty, so `/me` IS its own page."""
    config = site_config(root={"embed": {"origins": ["https://5thguards.example"]}})
    app, _ = build(config_dir, config)

    assert get(app, f"{site_pages.ME_PATH}?embed=1").status_code == 404
    assert get(app, "/?embed=1").status_code == 200
    assert csp(get(app, "/")) == "frame-ancestors 'self' https://5thguards.example"


@pytest.mark.parametrize("door", ["apply", "manage"])
def test_a_squadron_door_is_refused_under_embed(config_dir, bus, door):
    """Driven through the route: anonymous the door answers a sign-in redirect — under embed it is
    the site's not-found page, so a frame cannot even learn that a squadron exists."""
    app, _ = build(config_dir, embed_config())

    response = get(app, f"/group1/squads/7/{door}?embed=1")

    assert response.status_code == 404
    assert "Page not found" in response.text


def test_a_squadron_withdrawal_is_refused_under_embed(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    response = post(app, "/group1/squads/7/withdraw?embed=1")

    assert response.status_code == 404
    assert "Page not found" in response.text


def test_a_public_squadron_page_is_framed_as_usual(config_dir, bus):
    """The squadron's OWN page is public: the gate is about the doors, not the list."""
    app, _ = build(config_dir, embed_config())

    response = get(app, "/group1/squads?embed=1")

    assert response.status_code == 200
    assert "Page not found" not in response.text


# ------------------------------------------------------------------------------ the CSP header


def test_a_site_with_origins_lists_them_after_self(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    response = get(app, "/group1")

    assert csp(response) == "frame-ancestors 'self' https://5thguards.example http://localhost:8000"


def test_a_site_without_origins_may_be_framed_by_itself_only(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    response = get(app, "/")

    assert csp(response) == "frame-ancestors 'self'"


def test_the_embed_document_carries_the_same_value(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    response = get(app, "/group1?embed=1")

    assert csp(response) == "frame-ancestors 'self' https://5thguards.example http://localhost:8000"
    assert response.status_code == 200


def test_the_not_found_document_carries_its_site_value(config_dir, bus):
    """The gate's answer is a site document too, so it carries the site's own header."""
    app, _ = build(config_dir, embed_config())

    response = get(app, f"/group1{site_pages.ME_PATH}?embed=1")

    assert csp(response) == "frame-ancestors 'self' https://5thguards.example http://localhost:8000"


def test_x_frame_options_is_never_sent(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    for path in ("/", "/group1", "/group1?embed=1", f"/group1{site_pages.ME_PATH}?embed=1"):
        response = get(app, path)
        assert "x-frame-options" not in {name.lower() for name in response.headers}, path


# ------------------------------------------------- the prefix surface: every answer, every method
#
# The gate is decided from the PATH, before the router picks a route (see
# ``site_pages.SiteFrameGuard``), so a frame learns nothing from the method either. Driven through
# the real application, never the route table.

#: the site's only POST-only door: a GET on it used to answer the framework's ``405``.
POST_ONLY_DOOR = "/group1/squads/7/withdraw"

GROUP_CSP = "frame-ancestors 'self' https://5thguards.example http://localhost:8000"


def test_a_get_on_a_post_only_door_is_the_gate_s_answer(config_dir, bus):
    """Before the router: a method the door does not accept cannot reveal that the door exists."""
    app, _ = build(config_dir, embed_config())

    response = get(app, f"{POST_ONLY_DOOR}?embed=1")

    assert response.status_code == 404, "the framework's 405 reached a framed request"
    assert "Page not found" in response.text
    assert '{"detail"' not in response.text, "a JSON refusal leaked the address's existence"
    assert response.headers["content-type"].startswith("text/html")
    assert csp(response) == GROUP_CSP


def test_the_framework_405_carries_that_site_s_csp(config_dir, bus):
    """The ordinary (unframed) answer stays what it was — a 405 — and now carries the header."""
    app, _ = build(config_dir, embed_config())

    response = get(app, POST_ONLY_DOOR)

    assert response.status_code == 405
    assert response.headers["allow"] == "POST"
    assert response.json() == {"detail": "Method Not Allowed"}
    assert csp(response) == GROUP_CSP


def test_the_framework_404_keeps_its_body_and_gains_the_header(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    response = get(app, "/group1/nonexistent")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}, "the framework's body was replaced"
    assert csp(response) == GROUP_CSP


def test_the_json_sibling_carries_the_same_header(config_dir, bus):
    app, _ = build(config_dir, embed_config())

    response = get(app, f"/group1{site_pages.SEARCH_JSON_PATH}")

    assert response.status_code == 200
    assert csp(response) == GROUP_CSP


def test_a_path_that_belongs_to_no_site_carries_the_default_header(config_dir, bus):
    """The console's mount and the installation's fixed surface carry the baseline framing policy."""
    app, _ = build(config_dir, embed_config())

    for path in ("/console", "/auth/login", "/static/site.css", "/i18n/messages.js"):
        response = get(app, path)
        assert response.headers.get_list("content-security-policy") == ["frame-ancestors 'none'"], \
            path


def test_two_sites_never_exchange_origins(config_dir, bus):
    """Both mounts, one application: each answer carries its own site's framers and no other's."""
    config = site_config(root={"embed": {"origins": ["https://root-framer.example"]}},
                         group1={"embed": {"origins": ["https://client-framer.example"]}})
    app, _ = build(config_dir, config)
    root = "frame-ancestors 'self' https://root-framer.example"
    group = "frame-ancestors 'self' https://client-framer.example"

    for path in ("/", "/rankingz"):
        assert get(app, path).headers.get_list("content-security-policy") == [root], path
    for path in ("/group1", "/group1/nonexistent", f"/group1{site_pages.SEARCH_JSON_PATH}"):
        assert get(app, path).headers.get_list("content-security-policy") == [group], path


def test_the_guard_survives_a_live_rebuild_twice(config_dir, bus):
    """The guard belongs to the PREFIX, not to the table: two rebuilds leave ONE header and ONE gate."""
    app, registrar = build(config_dir, embed_config())

    site_pages.rebuild(registrar, app)
    site_pages.rebuild(registrar, app)

    assert get(app, "/group1").headers.get_list("content-security-policy") == [GROUP_CSP]
    gated = get(app, f"{POST_ONLY_DOOR}?embed=1")
    assert gated.status_code == 404
    assert "Page not found" in gated.text
    assert gated.headers.get_list("content-security-policy") == [GROUP_CSP]
    assert get(app, POST_ONLY_DOOR).headers.get_list("content-security-policy") == [GROUP_CSP]
    guards = [entry.cls for entry in app.user_middleware].count(site_pages.SiteFrameGuard)
    assert guards == 1, f"the rebuild duplicated the guard ({guards} installed)"



# ---------------------------------------------------------------------------- the height message


def test_the_embed_document_posts_its_height():
    """The message is a few lines in an existing site script, guarded by the body's own class."""
    text = SITE_LIVE.read_text(encoding="utf-8")
    assert 'type: "dcssb-embed-height"' in text
    assert "Math.ceil(document.documentElement.scrollHeight)" in text
    assert "ResizeObserver" in text
    assert 'postMessage(' in text and ', "*")' in text
    assert 'classList.contains("embed")' in text, "the height post is not guarded by the body class"


def test_the_height_message_only_leaves_a_framed_document(config_dir, bus):
    """A normal page carries no ``embed`` body class, so the guard leaves the script without work."""
    app, _ = build(config_dir, embed_config())

    normal = get(app, "/group1").text
    framed = get(app, "/group1?embed=1").text

    assert "class=\"embed\"" not in normal
    assert "class=\"embed\"" in framed
    assert "/static/site-live.js" in normal and "/static/site-live.js" in framed


# --------------------------------------------------------------------------- the gate's vocabulary


@pytest.mark.parametrize("path, private", [
    ("/me", True),
    ("/me/", True),
    ("/me/aar", True),
    ("/squads/7", False),
    ("/squads/7/apply", True),
    ("/squads/7/manage", True),
    ("/squads/7/withdraw", True),
    ("/squads/7/apply/", True),
    ("/carrier/trap/9", True),
    ("/carrier/u-somebody", False),
    ("/rankings", False),
    ("/", False),
])
def test_the_private_address_table(path, private):
    assert site_pages.embed_private(path) is private


def test_a_site_address_drops_the_prefix():
    """The gate is phrased in site addresses, so the prefix is removed before it is asked."""
    from starlette.requests import Request

    class _Context:
        prefix = "/group1"

    request = Request({"type": "http", "path": "/group1/me", "query_string": b"", "headers": []})

    assert site_pages.site_path(_Context(), request) == "/me"


# ------------------------------------------------------------------------------- the stylesheet


def test_the_embed_rules_read_tokens_only():
    text = SITE_CSS.read_text(encoding="utf-8")
    assert "--embed-pad:" in text, "the embedded stage padding is not a token"
    assert re.search(r"body\.embed \.in \{[^}]*padding-left: var\(--embed-pad\)", text), (
        "the embedded stage does not drop its outer gutter")
    assert re.search(r"body\.embed \.hero \.in \{[^}]*min-height: auto", text), (
        "the embedded hero still claims a viewport band")
    for rule in re.findall(r"body\.embed[^{]*\{([^}]*)\}", text):
        assert not re.search(r"\b\d+(?:\.\d+)?px\b", rule), f"a literal length in an embed rule: {rule}"
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", rule), f"a literal colour in an embed rule: {rule}"


def test_the_shell_is_the_only_owner_of_the_chrome():
    """One base template: the chrome is switched off, never re-drawn elsewhere."""
    text = SITE_BASE.read_text(encoding="utf-8")
    assert text.count('class="top"') == 1
    assert text.count('class="foot"') == 1
    assert "{%- set framed = embed is defined and embed -%}" in text, (
        "the shell reads `embed` once, through the alias that tolerates a caller without it")
    assert "{% if not framed %}" in text
    assert 'class="embed"' in text
