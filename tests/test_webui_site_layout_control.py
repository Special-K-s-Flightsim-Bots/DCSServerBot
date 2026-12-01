"""The Site settings page's Squadrons layout switch: one row, two pills, one leaf.

Each pin is a promise the row makes:

* the row draws the two values the model offers and checks the one the site stores — a site
  storing ``list`` shows List, a site storing nothing shows the shipped default, Cards;
* a choice pressed but not saved is drawn from the session's draft, and the file stays untouched;
* a save of ``list`` writes the leaf, and the page that comes back reads it from the FILE;
* a save that leaves Cards selected drops the leaf (and the empty ``layout:`` map), so an unset
  site keeps following the shipped default;
* a posted value the page does not offer is refused, naming the key and the value, with the file
  byte-identical;
* the row is drawn in exactly the cards the section switches are, and for no other audience.

Driven through the real application (the production factory, the shell, the local backend and a
stub cluster), with the page's own form: every CSRF token and revision is read out of a rendered
page.
"""
from __future__ import annotations

import re
from html import unescape

import pytest

from services.webservice import mount, site_pages, sites
from services.webservice.auth import local as local_auth
from services.webservice.pages import site_config as site_page
from test_webui_site_settings import (  # noqa: F401 - the page's harness, reused
    ADMIN, GROUP_ADMIN, cluster, notice_of, open_page, page_path, post, save_path, sign_in_as,
    token_of,
)
from test_webui_write_pause import PASSWORD, build, client

#: a signed-in identity the page does not admit: it holds no cluster role and no scope.
NO_CAPABILITY = "player"

BOT_YAML = """\
roles:
  Admin:
    - specialk
  DCS:
    - guards-admin
    - other-admin
    - player
"""

SERVERS_YAML = """\
SRS-1:
  managed_by:
    - 5th Guards
SRS-2:
  managed_by:
    - Other Token
"""

#: ``guards`` stores the dense layout, ``root`` stores nothing (the shipped default), ``others``
#: belongs to the second group admin.
SITE_YAML = """\
sites:
  root:
    slug: ""
    branding:
      title: Community
  guards:
    group_role: "5th Guards"
    slug: guards
    layout:
      squadrons: list
    branding:
      title: Guards
  others:
    group_role: "Other Token"
    slug: others
"""


def _users() -> list[dict]:
    """The four identities these pins need: an Admin, two managers of one token each, and a stranger."""
    password = local_auth.hash_password(PASSWORD, iterations=local_auth.MIN_ITERATIONS)
    return [{"username": ADMIN, "roles": ["Admin"], "password_hash": password},
            {"username": GROUP_ADMIN, "roles": ["DCS"], "scope": ["5th Guards"],
             "password_hash": password},
            {"username": "other-admin", "roles": ["DCS"], "scope": ["Other Token"],
             "password_hash": password},
            {"username": NO_CAPABILITY, "roles": ["DCS"], "password_hash": password}]


@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "bot.yaml").write_text(BOT_YAML, encoding="utf-8")
    (tmp_path / "servers.yaml").write_text(SERVERS_YAML, encoding="utf-8")
    (tmp_path / "site.yaml").write_text(SITE_YAML, encoding="utf-8")
    return tmp_path


@pytest.fixture
def app(config_dir):
    return build(config_dir, cluster(), users=_users())


@pytest.fixture
def site_file(config_dir):
    return config_dir / sites.SITE_FILE


@pytest.fixture(autouse=True)
def empty_store():
    """The draft store is PROCESS state: every pin starts from an empty one and leaves none behind."""
    site_pages.reset_drafts()
    try:
        yield
    finally:
        site_pages.reset_drafts()


def draft_path() -> str:
    return mount.url(site_page.SITE_CONFIG_DRAFT_PATH)


def layout_inputs(html: str, key: str) -> dict[str, bool]:
    """The row's radios for *key*: posted value -> whether the page checked it."""
    pattern = re.compile(
        r'<input type="radio" name="f\.sites\.' + re.escape(key)
        + r'\.layout\.squadrons" value="([^"]+)"([^>]*)>')
    return {match.group(1): "checked" in match.group(2) for match in pattern.finditer(html)}


def pages_block(html: str, key: str) -> str:
    """*key*'s PAGES block — the one section that owns "which page, in what form"."""
    card = html[html.index(f'data-sc-card="{key}"'):]
    start = card.index('data-sc-block="pages"')
    return card[start:card.index("</section>", start)]


# ============================================================ 1. the row draws the stored value

@pytest.mark.asyncio
async def test_the_row_draws_both_values_and_checks_the_stored_one(app):
    """A site storing ``list`` shows List; a site storing nothing shows the default, Cards."""
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
    assert layout_inputs(html, "guards") == {"cards": False, "list": True}
    assert layout_inputs(html, "root") == {"cards": True, "list": False}
    # ONE control, in the PAGES block, beside the language leaf, in the page's existing pill idiom
    block = pages_block(html, "guards")
    assert 'name="f.sites.guards.layout.squadrons"' in block, "the row left the PAGES block"
    assert 'name="f.sites.guards.lang"' in block, "the row is not beside the language leaf"
    assert 'class="st-w sc-seg"' in block, "the row is not the page's segmented control"
    assert block.count('class="sc-pill"') == 2, "the row is not two pills"
    assert "<select" not in block, "the row introduced a select"
    # the row posts with the card's own form, which is the page's async save form
    form = re.search(r'<form class="sc-form" id="sc-save-guards"[^>]*>', html)
    assert form is not None, "the card's save form is missing"
    assert "data-async" in form.group(0), "the row's form is not the async save form"


@pytest.mark.asyncio
async def test_the_row_states_the_key_and_a_translated_label_and_hint(app):
    """The label line, the hint and both pill labels are the page's own translated chrome."""
    from services.webservice import i18n

    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
    block = pages_block(html, "guards")
    assert "layout.squadrons" in block, "the row does not name the key it writes"
    for msgid in (site_page.SITE_LAYOUT_Q, site_page.SITE_LAYOUT_HINT,
                  site_page.SITE_LAYOUT_LABELS["cards"], site_page.SITE_LAYOUT_LABELS["list"]):
        assert i18n._(msgid) == msgid, "a row string is not a marked msgid"
        assert msgid in block, f"the row does not print {msgid!r}"


# ============================================================ 2. the draft, then the save

@pytest.mark.asyncio
async def test_a_typed_choice_is_drawn_from_the_draft_and_a_save_writes_the_leaf(app, site_file):
    """A pill pressed but not saved survives the page's own re-render; Save writes it to the file."""
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        typed_reply = await http.post(draft_path(), data={
            "_csrf_token": token_of(html), site_page.SITE_KEY_FIELD: "root",
            "f.sites.root.layout.squadrons": "list"})
        assert typed_reply.status_code == 200, typed_reply.text[:400]
        typed = await open_page(http)
        assert layout_inputs(typed, "root") == {"cards": False, "list": True}, (
            "the page did not draw the choice the draft carries")
        assert "layout" not in (sites.load_site_block(site_file.parent) or {})["root"], (
            "a draft wrote the leaf into the file")

        reply = await post(http, typed, {site_page.SITE_KEY_FIELD: "root",
                                         "f.sites.root.layout.squadrons": "list"})
        assert reply.status_code == 303, reply.text[:400]
        landed = await open_page(http)
    assert site_pages.draft_count() == 0, "the save left the draft behind"
    block = sites.load_site_block(site_file.parent) or {}
    assert block["root"]["layout"]["squadrons"] == "list", block["root"]
    assert layout_inputs(landed, "root") == {"cards": False, "list": True}, (
        "the page that came back does not read the saved leaf")


# ============================================================ 3. the default is absence

@pytest.mark.asyncio
async def test_a_save_that_leaves_cards_selected_drops_the_leaf(app, site_file):
    """Cards IS the shipped default, so choosing it removes the decision — map and leaf both."""
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        reply = await post(http, html, {site_page.SITE_KEY_FIELD: "guards",
                                        "f.sites.guards.layout.squadrons": "cards"})
        assert reply.status_code == 303, reply.text[:400]
        landed = await open_page(http)
    block = sites.load_site_block(site_file.parent) or {}
    assert "layout" not in block["guards"], block["guards"]
    assert layout_inputs(landed, "guards") == {"cards": True, "list": False}


@pytest.mark.asyncio
async def test_an_unset_site_saved_with_cards_writes_nothing(app, site_file):
    """A site that stores nothing keeps following the shipped default, byte for byte."""
    before = site_file.read_bytes()
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        reply = await post(http, html, {site_page.SITE_KEY_FIELD: "root",
                                        "f.sites.root.layout.squadrons": "cards"})
        assert reply.status_code == 303, reply.text[:400]
    assert site_file.read_bytes() == before, "a save of the default wrote the file"
    assert "layout" not in (sites.load_site_block(site_file.parent) or {})["root"]


# ============================================================ 4. a value outside the vocabulary

@pytest.mark.asyncio
async def test_a_value_the_page_does_not_offer_is_refused_with_the_key_and_value(app, site_file):
    """The parser's own sentence, naming the key and the value; nothing is written."""
    before = site_file.read_bytes()
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        reply = await post(http, html, {site_page.SITE_KEY_FIELD: "guards",
                                        "f.sites.guards.layout.squadrons": "grid"})
        assert reply.status_code == 303, reply.text[:400]
        landed = await open_page(http)
    notice = unescape(notice_of(landed))
    assert "sites.guards.layout.squadrons" in notice, notice
    assert "'grid' is not a layout" in notice, notice
    assert site_file.read_bytes() == before, "a refused save wrote the file"


# ============================================================ 5. the audience

@pytest.mark.asyncio
async def test_the_row_is_drawn_for_the_same_audience_as_the_section_switches(app):
    """The card's own gate (``site_in_scope`` under the page's ``site.view``) is the row's gate.

    The row carries no gate of its own: it is drawn wherever the section switches are drawn, and
    an identity the page does not admit gets neither the card nor the row.
    """
    async with client(app) as http:
        await sign_in_as(http, GROUP_ADMIN)
        own = await open_page(http)
    assert 'name="f.sites.guards.sections.' in own, "the fixture draws no section switch"
    assert 'name="f.sites.guards.layout.squadrons"' in own, "the row is missing where the switches are"
    assert 'data-sc-card="others"' not in own, "the scope gate drew another site's card"

    async with client(app) as http:
        await sign_in_as(http, "other-admin")
        other = await open_page(http)
    assert 'data-sc-card="others"' in other
    assert 'name="f.sites.others.sections.' in other
    assert 'name="f.sites.others.layout.squadrons"' in other
    assert 'data-sc-card="guards"' not in other
    assert "f.sites.guards.layout.squadrons" not in other

    async with client(app) as http:
        await sign_in_as(http, NO_CAPABILITY)
        refused = await http.get(page_path())
    assert refused.status_code in (401, 403), refused.status_code
    assert "layout.squadrons" not in refused.text, "a refused page still drew the row"
