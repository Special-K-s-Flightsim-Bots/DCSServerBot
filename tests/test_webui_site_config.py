"""The Site settings card's Embedding block, driven through the real ASGI application.

The block is one switch and its origin rows. This suite pins the four promises it makes:

* the card DRAWS it — a plain, never-disabled checkbox, one editable row per origin, an Add and a
  per-row remove, and the row's own pattern (the parser's grammar, so a typo is refused in the card);
* a tick and two origins SAVE ``embed: {origins: [...]}`` for that site, and the file says so;
* unticking DROPS the whole key — absence is the default, like every other content key at default;
* a bad origin is refused with a sentence naming the value and NOTHING is written, while a form that
  does not carry the switch at all (a stale page) leaves the block alone.

Every assertion reads the served ``site.yaml`` or the rendered markup, never a model built by the
test.
"""
from __future__ import annotations

import re

import pytest

from urllib.parse import urlencode

from services.webservice import mount, sites
from services.webservice.pages import site_config as site_page

from test_webui_site_settings import (  # noqa: F401 - fixtures and helpers imported on purpose
    ADMIN, app, config_dir, site_file, open_page, notice_of, post, save_path, sign_in_as, token_of,
)
from test_webui_write_pause import client, sign_in  # noqa: F401 - fixtures imported on purpose

SITE = "guards"
EMBED_FIELD = site_page.SITE_EMBED_FIELD
ORIGINS = f"f.sites.{SITE}.embed.origins"

#: one site carrying an embed block already — the untick and the bad-origin pins start from it.
SITE_YAML_EMBEDDED = """\
# the public site's settings — comments and key order are part of the file
sites:
  root:
    slug: ""
    branding:
      title: Community
  guards:
    group_role: "5th Guards"
    slug: guards
    character: pve
    embed:
      origins:
        - https://first.example
    branding:
      title: Guards
  others:
    group_role: "Other Token"
    slug: others
"""


@pytest.fixture
def embedded(site_file):
    """The page's own site file with an embed block on the ``guards`` site."""
    site_file.write_text(SITE_YAML_EMBEDDED, encoding="utf-8")
    return site_file


def block_of(site_file) -> dict:
    """The ``sites:`` block the loader reads off the served file."""
    return dict(sites.load_site_block(site_file.parent) or {})


async def post_pairs(http, html: str, fields: list[tuple[str, str]]):
    """POST one card's form with REPEATED names, in order (the origin rows and the switch need it)."""
    body = [("_csrf_token", _csrf(html)), ("_revision", _revision(html)), ("_site", SITE), *fields]
    return await http.post(save_path(), content=urlencode(body),
                           headers={"content-type": "application/x-www-form-urlencoded"})


def _csrf(html: str) -> str:
    match = re.search(r'name="_csrf_token" value="([^"]*)"', html)
    assert match, "the page rendered no CSRF field"
    return match.group(1)


def _revision(html: str) -> str:
    match = re.search(r'name="_revision" value="([^"]*)"', html)
    assert match, "the page rendered no revision field"
    return match.group(1)


def embed_chunk(html: str, key: str = SITE) -> str:
    """The markup of ONE card's Embedding block, from its attribute to the next section."""
    start = html.index(f'data-sc-embed="', html.index(f'data-sc-card="{key}"'))
    return html[start:html.index("</section>", start)]


# ------------------------------------------------------------------------- the card's markup

@pytest.mark.asyncio
async def test_the_card_draws_the_embedding_block_never_disabled(app):
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)

    chunk = embed_chunk(html)
    assert f'name="{EMBED_FIELD}" value="0"' in chunk, "the unticked state is not stated"
    tick = re.search(r'<input type="checkbox" name="%s" value="1"([^>]*)>' % re.escape(EMBED_FIELD),
                     chunk)
    assert tick, "the block draws no checkbox"
    assert "disabled" not in tick.group(1), "the checkbox is drawn disabled — a greyed tick reads as a defect"
    assert f'name="{EMBED_FIELD}" value="1"' in chunk
    assert "Allow other websites to embed this site" in chunk
    # the rows: the shared list contract, the parser's grammar on every input, an Add and a remove
    assert f'data-cfg-list="sites.{SITE}.embed.origins"' in chunk
    assert f'name="{ORIGINS}"' in chunk
    assert "data-cfg-add" in chunk and "data-cfg-remove" in chunk
    pattern = re.search(r'pattern="([^"]+)"', chunk)
    assert pattern and pattern.group(1) == site_page.SITE_EMBED_PATTERN
    assert "https?://" in pattern.group(1)


@pytest.mark.asyncio
async def test_a_stored_origin_is_drawn_as_an_editable_row(app, embedded):
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)

    chunk = embed_chunk(html)
    assert 'value="https://first.example"' in chunk
    assert "checked" in re.search(r'<input type="checkbox" name="%s" value="1"([^>]*?)>'
                                  % re.escape(EMBED_FIELD), chunk).group(1)


# ---------------------------------------------------------------------------- the writes

@pytest.mark.asyncio
async def test_a_tick_with_two_origins_is_written_for_that_site(app, site_file):
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        reply = await post_pairs(http, html, [
            (EMBED_FIELD, "0"), (EMBED_FIELD, "1"),
            (ORIGINS, "https://5thguards.example"),
            (ORIGINS, "http://localhost:8000"),
            (ORIGINS, ""),
        ])
        assert reply.status_code == 303, reply.text[:400]
        landed = await open_page(http)

    assert "Saved" in notice_of(landed), notice_of(landed)
    block = block_of(site_file)
    assert block[SITE]["embed"] == {"origins": ["https://5thguards.example",
                                               "http://localhost:8000"]}
    text = site_file.read_text(encoding="utf-8")
    assert "embed:" in text and "https://5thguards.example" in text
    assert "origins: []" not in text


@pytest.mark.asyncio
async def test_unticking_drops_the_whole_key(app, embedded):
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        reply = await post_pairs(http, html, [
            (EMBED_FIELD, "0"),
            (ORIGINS, "https://first.example"),
            (ORIGINS, ""),
        ])
        assert reply.status_code == 303
        landed = await open_page(http)

    assert "Saved" in notice_of(landed), notice_of(landed)
    assert "embed" not in block_of(embedded)[SITE]
    assert "embed:" not in embedded.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_bad_origin_is_refused_in_the_card_and_nothing_is_written(app, embedded):
    before = embedded.read_bytes()
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        reply = await post_pairs(http, html, [
            (EMBED_FIELD, "0"), (EMBED_FIELD, "1"),
            (ORIGINS, "https://first.example"),
            (ORIGINS, "https://broken.example/path"),
            (ORIGINS, ""),
        ])
        assert reply.status_code == 303
        landed = await open_page(http)

    notice = notice_of(landed)
    assert "sites.guards.embed.origins" in notice, notice
    assert "https://broken.example/path" in notice, notice
    assert embedded.read_bytes() == before, "a refused origin changed the file"


@pytest.mark.asyncio
async def test_a_tick_with_no_origin_is_refused_rather_than_saved_empty(app, site_file):
    before = site_file.read_bytes()
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        reply = await post_pairs(http, html, [(EMBED_FIELD, "0"), (EMBED_FIELD, "1"),
                                              (ORIGINS, "")])
        assert reply.status_code == 303
        landed = await open_page(http)

    assert site_page.SITE_EMBED_EMPTY in notice_of(landed) or \
        "at least one origin" in notice_of(landed), notice_of(landed)
    assert site_file.read_bytes() == before


@pytest.mark.asyncio
async def test_a_form_that_could_not_draw_the_block_leaves_it_alone(app, embedded):
    """A save posted before this block existed carries no switch: it must not delete the key."""
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        html = await open_page(http)
        reply = await post(http, html, {"_site": SITE,
                                        f"f.sites.{SITE}.branding.title": "Guards"})
        assert reply.status_code == 303

    assert block_of(embedded)[SITE]["embed"] == {"origins": ["https://first.example"]}


# --------------------------------------------------------- the uploaded sheet's content policy

LEGIT_SHEET = "--brass: #7a4bd1;\n--fg: #f5eee1;\n"


def sheet_upload_path() -> str:
    return mount.url(site_page.SITE_SHEET_UPLOAD_PATH)


def sheet_file(config_dir):
    return config_dir / sites.ASSET_DIR / sites.SHEET_LEAF


async def upload_sheet(http, html: str, key: str, payload: bytes,
                       filename: str = "theme.css", content_type: str = "text/css"):
    return await http.post(sheet_upload_path(),
                           data={"_csrf_token": token_of(html), "_site": key},
                           files={site_page.SITE_SHEET_FILE_FIELD: (filename, payload,
                                                                     content_type)})


@pytest.mark.asyncio
async def test_a_sheet_with_url_is_refused_and_nothing_is_staged(app, config_dir, monkeypatch):
    target = sheet_file(config_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(LEGIT_SHEET, encoding="utf-8")
    before = target.read_bytes()
    calls: list = []
    monkeypatch.setattr(site_page, "stage_sheet_file",
                        lambda payload, where: calls.append((where, len(payload))))
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        reply = await upload_sheet(http, await open_page(http), SITE,
                                   b"--brass: url(https://host/x.png);\n")
        landed = await open_page(http)
    assert reply.status_code == 303
    assert "url() is not accepted" in notice_of(landed), notice_of(landed)
    assert calls == [], f"a refused sheet reached the writer: {calls}"
    assert target.read_bytes() == before, "a refused sheet replaced the file in force"
    assert block_of(config_dir / sites.SITE_FILE)[SITE].get("theme", {}).get("sheet") is None


@pytest.mark.asyncio
async def test_a_sheet_with_an_at_rule_is_refused_and_nothing_is_staged(
        app, config_dir, monkeypatch):
    target = sheet_file(config_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(LEGIT_SHEET, encoding="utf-8")
    before = target.read_bytes()
    calls: list = []
    monkeypatch.setattr(site_page, "stage_sheet_file",
                        lambda payload, where: calls.append((where, len(payload))))
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        reply = await upload_sheet(
            http, await open_page(http), SITE,
            b'@import url("https://host/x.css");\n')
        landed = await open_page(http)
    assert reply.status_code == 303
    assert "at-rule is not accepted" in notice_of(landed), notice_of(landed)
    assert calls == [], f"a refused sheet reached the writer: {calls}"
    assert target.read_bytes() == before, "a refused sheet replaced the file in force"
    assert block_of(config_dir / sites.SITE_FILE)[SITE].get("theme", {}).get("sheet") is None


@pytest.mark.asyncio
async def test_a_custom_property_sheet_is_still_accepted(app, config_dir):
    async with client(app) as http:
        await sign_in_as(http, ADMIN)
        reply = await upload_sheet(http, await open_page(http), SITE,
                                   LEGIT_SHEET.encode("utf-8"))
        landed = await open_page(http)
    assert reply.status_code == 303
    assert "The sheet was uploaded" in notice_of(landed), notice_of(landed)
    assert sheet_file(config_dir).read_text(encoding="utf-8") == LEGIT_SHEET
    assert block_of(config_dir / sites.SITE_FILE)[SITE]["theme"]["sheet"] == sites.SHEET_LEAF
