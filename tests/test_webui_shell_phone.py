"""The console's shell at phone width: the rail as a drawer, rendered and PRESSED in a browser.

WHAT THIS SUITE PINS
--------------------
Everything here is a BROWSER check (headless Chromium through :mod:`tests.console_phone_probe`),
because every claim is about a layout the stylesheet computes and a control a person presses:

* the geometry token the shell's offsets read resolves to the desktop bar's height at 1440 and 900
  and to the two-row bar's height at 430 — the one place a token declared on ``html``/``:root``
  would be outranked inside the breakpoint;
* the menu control is drawn at the phone width and not above it, and it names the rail it controls;
* nothing scrolls sideways at 430, on the neutral page and on the ticket page (the heaviest content
  the console carries);
* the identity chip, the language pill, the theme pair and the status pills are all on screen at 430;
* pressing the control opens the drawer, EVERY rail entry becomes visible with it, and Escape and a
  press on the scrim both close it.

The STATIC half — that the sheet's desktop declarations still compute to their pre-change values and
that the phone block exists — lives in ``test_webui_console_css``; the half that says the control is
chrome drawn by ``base.html`` on every page lives in ``test_webui_console_layout``.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

from conftest import (asgi_client, create_app, ensure_playwright_browser, install_shell,
                      link_or_copy)
from services.webservice import mount, readmodels
from test_webui_dashboard import (BOT_YAML, Status, _build, _config, _login, _source, node,
                                  player, server)
from test_webui_write_pause import sign_in

REPO = Path(__file__).resolve().parent.parent
PROBE = REPO / "tests" / "console_phone_probe.py"
RAIL_PROBE = REPO / "tests" / "console_rail_probe.py"

#: THE THREE PAGES the shell is measured on: the dashboard (a neutral page), the players roster (a
#: list page whose rows are wide) and one ticket (the heaviest content this round added). None is
#: designed for a phone by itself — the shell is.
PAGES = ("dashboard", "players", "ticket")

#: The roster the two table pages are rendered from: a name and a mission longer than a 402px card,
#: because a table that gives up its columns is only visible on content that could fill them.
FLEET = (
    server(name="Training Caucasus — Joint Ops Evening Rotation",
           mission="Caucasus_Training_v1.4_Final.miz",
           players=(player(name="Maverick", ucid="0" * 32),
                    player(name="Wraith", ucid="1" * 32))),
    server(name="Rotorheads", status=Status.PAUSED,
           mission="Rotorheads_Dynamic_Campaign_Afghanistan.miz"),
)

#: A single-line row at 12.5px with the cell padding the sheet declares (9px top and bottom). Anything
#: above this is a cell that wrapped.
ONE_LINE = 60

#: The widths the probe measures, and the bar height each must report: the desktop bar is ``--nav-h``
#: (58px) and stays so at 900 (the breakpoint is 760); at 430 the bar is two rows of 36px controls
#: with 6+6px padding and a 4px row gap.
BAR_HEIGHTS = ((1440, "58px"), (900, "58px"), (430, "94px"))


def _config_dir(directory: Path) -> Path:
    config = directory / "config"
    (config / "services").mkdir(parents=True, exist_ok=True)
    (config / "services" / "bot.yaml").write_text(BOT_YAML, encoding="utf-8")
    return config


class _Pages:
    """The rendered documents the probe measures, written from the REAL app and shell."""

    def __init__(self, dashboard: str, players: str, ticket: str):
        self.dashboard = dashboard
        self.players = players
        self.ticket = ticket


async def _render(config: Path) -> _Pages:
    """The dashboard, the players roster and one ticket, rendered through the shipped templates.

    The two console pages read the same stub fleet — a long server name and a long mission, so a
    table that wraps its cells is measured rather than a table too narrow to show it. The ticket page
    is the plugin's own route, so it is rendered through the same action doubles its own suite uses —
    the page, its shell and its stylesheet are the production ones.
    """
    from services.webservice import contributors
    from plugins.tickets import webui as tickets_page
    from test_webui_plugin_pages import OPEN_ID, _Stub, _app

    app, _registrar = _build(config)
    app.state.webui_source_provider = lambda: _source(servers=list(FLEET), node_obj=node(instances={}))
    async with asgi_client(app) as http:
        await _login(http)
        dashboard = (await http.get("/")).text
        players = (await http.get("/players?show=online")).text

    contributors.set_contributors({tickets_page.OWNER: tickets_page.register_pages})
    try:
        ticket_app = _app(config, _Stub())
        async with asgi_client(ticket_app) as http:
            await sign_in(http, "specialk")
            response = await http.get(tickets_page.TICKET_PATH.format(ticket_id=OPEN_ID))
        assert response.status_code == 200, response.text[:600]
    finally:
        contributors.set_contributors({})
    return _Pages(dashboard, players, response.text)


def _measure(directory: Path) -> dict:
    """:func:`probe`'s report, or a skip when this interpreter has no browser."""
    ensure_playwright_browser(sys.executable)
    finished = subprocess.run([sys.executable, str(PROBE), str(directory),
                               str(directory / "shots")],
                              capture_output=True, text=True, encoding="utf-8", timeout=600,
                              check=True)
    payload = json.loads(finished.stdout.strip().splitlines()[-1])
    if isinstance(payload, dict) and payload.get("unavailable"):
        pytest.skip(payload["unavailable"])
    return payload


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    """``{(page, width): row}`` and ``{page: drawer report}`` from the real templates."""
    directory = tmp_path_factory.mktemp("console-phone")
    pages = directory / "pages"
    pages.mkdir()
    rendered = asyncio.run(_render(_config_dir(directory)))
    (pages / "dashboard.html").write_text(rendered.dashboard, encoding="utf-8")
    (pages / "players.html").write_text(rendered.players, encoding="utf-8")
    (pages / "ticket.html").write_text(rendered.ticket, encoding="utf-8")
    link_or_copy(REPO / "services" / "webservice" / "static", pages / "static")
    report = _measure(pages)
    rows = {(row["page"], row["width"]): row for row in report["rows"]}
    drawer = {row["page"]: row for row in report["drawer"]}
    return rows, drawer


def _row(measured, page: str, width: int) -> dict:
    rows, _drawer = measured
    return rows[(page, width)]


# --------------------------------------------------- the rail's scroll and pinned foot door
#: extra rail entries appended to the real dashboard nav so the list is taller than a 700px viewport
EXTRA_RAIL_ENTRIES = 20


async def _render_tall(config: Path) -> str:
    """The real console dashboard with a public site enabled and a rail taller than 700px."""
    app = create_app()
    settings = dict(_config())
    settings.update({"sites": {"root": {"slug": ""}}})
    install_shell(app, node=types.SimpleNamespace(master=True, config_dir=str(config)),
                  config=settings)
    app.state.webui_source_provider = lambda: _source(servers=[], node_obj=node(instances={}))
    async with asgi_client(app) as http:
        await _login(http)
        response = await http.get(mount.CONSOLE_PREFIX)
    assert response.status_code == 200, response.text[:600]
    html = response.text
    start = html.index('<nav class="nav">')
    close = html.index("</nav>", start)
    extra = "".join(
        f'<a href="/console/plugin-{index}"><span class="ic"></span>Plugin {index}</a>'
        for index in range(EXTRA_RAIL_ENTRIES))
    return html[:close] + extra + html[close:]


def _measure_rail(directory: Path) -> dict:
    """:func:`RAIL_PROBE`'s report, or a skip when this interpreter has no browser."""
    ensure_playwright_browser(sys.executable)
    finished = subprocess.run([sys.executable, str(RAIL_PROBE), str(directory)],
                              capture_output=True, text=True, encoding="utf-8", timeout=600,
                              check=True)
    payload = json.loads(finished.stdout.strip().splitlines()[-1])
    if isinstance(payload, dict) and payload.get("unavailable"):
        pytest.skip(payload["unavailable"])
    return payload


@pytest.fixture(scope="module")
def tall_rail(tmp_path_factory):
    """The tall rail measured at 1440x700, in the 430px drawer, and with scripting off."""
    directory = tmp_path_factory.mktemp("console-tall-rail")
    pages = directory / "pages"
    pages.mkdir()
    (pages / "tall.html").write_text(asyncio.run(_render_tall(_config_dir(directory))),
                                     encoding="utf-8")
    link_or_copy(REPO / "services" / "webservice" / "static", pages / "static")
    return _measure_rail(pages)


def test_the_rail_scrolls_and_pins_the_door_at_1440x700(tall_rail):
    """A rail taller than the viewport scrolls inside itself and keeps the door within the frame."""
    row = tall_rail["rows"][0]
    assert row["innerW"] == 1440 and row["innerH"] == 700
    assert row["sideH"] <= row["innerH"], f"the rail grew past the viewport: {row['sideH']}px"
    assert row["side"]["b"] <= row["innerH"], f"the rail's bottom is off screen: {row['side']}"
    assert row["navScrollH"] > row["navClientH"], (
        f"the list is not scrolling: client {row['navClientH']} vs scroll {row['navScrollH']}")
    assert row["doorCount"] == 1, "the rail renders no foot door"
    assert row["door"]["b"] <= row["innerH"] + 1, (
        f"the door's bottom edge is off screen: {row['door']} in a {row['innerH']}px viewport")
    assert row["door"]["y"] >= 0


def test_the_phone_drawer_still_carries_every_entry_and_the_door(tall_rail):
    """At 430 the drawer lists every entry (the door included) and keeps it reachable by scrolling."""
    report = tall_rail["drawer"][0]
    closed, opened = report["closed"], report["opened"]
    assert closed["open"] is False and closed["navShown"] == 0
    assert opened["open"] is True
    assert opened["allLinks"] >= 12, f"the tall rail holds only {opened['allLinks']} links"
    assert opened["navShown"] == opened["allLinks"], (
        f"{opened['navShown']} of {opened['allLinks']} rail links became reachable")
    assert opened["navScrollH"] > opened["navClientH"]
    assert opened["doorShown"] is True, "the foot door is not visible in the open drawer"
    assert opened["door"]["b"] <= opened["panel"]["b"] + 1, (
        f"the foot door is off the drawer's bottom edge: {opened['door']} in {opened['panel']}")


def test_with_scripting_off_the_tall_rail_keeps_the_door_reachable(tall_rail):
    """The no-script band leaves the door inside the rail and drawn."""
    blind = tall_rail["noscript"][0]
    assert blind["position"] == "static"
    assert blind["allLinks"] >= 12 and blind["navShown"] == blind["allLinks"], (
        f"{blind['navShown']} of {blind['allLinks']} rail links are drawn without scripting")
    assert blind["doorShown"] is True, "the foot door is not drawn in the no-script rail"
    assert blind["door"]["x"] >= blind["rail"]["x"] and \
        blind["door"]["r"] <= blind["rail"]["r"] + 1, (
        f"the door escapes the rail band horizontally: {blind['door']} in {blind['rail']}")
    assert blind["door"]["y"] >= blind["rail"]["y"] and \
        blind["door"]["b"] <= blind["rail"]["b"] + 1, (
        f"the door escapes the rail band vertically: {blind['door']} in {blind['rail']}")


# ------------------------------------------------------------------ the geometry token, three widths

@pytest.mark.parametrize("page", PAGES)
def test_the_bar_height_token_follows_the_bar_it_names(measured, page):
    """``--top-h`` is the bar's own height at every width the page is read at."""
    for width, expected in BAR_HEIGHTS:
        row = _row(measured, page, width)
        assert row["topH"] == expected, f"{page}@{width}: --top-h resolves to {row['topH']!r}"
        assert row["railH"] == "0px", f"{page}@{width}: the drawer is not in the flow"
        # the token is not a promise: it is the height the bar actually paints at
        assert row["barH"] == int(expected.replace("px", "")), \
            f"{page}@{width}: the bar paints {row['barH']}px and the token says {expected}"


def test_the_region_offsets_resolve_to_their_pre_change_values_at_1440(measured):
    """The tokenised declarations compute to the numbers they replaced, read in the browser.

    ``.tbl`` shipped ``calc(100vh - 420px)``: at a 900px viewport that is 480px. The rule now reads
    ``--top-h``/``--rail-h`` (58 + 0) and must resolve to exactly 480px — and the three log regions to
    580/600/640px — so the desktop layout is not re-laid-out by the tokens.
    """
    row = _row(measured, "dashboard", 1440)
    expected = {"tbl": "480px", "logRight": "580px", "logExpanded": "600px", "logsPage": "640px"}
    assert row["computed"] == expected, (
        f"the tokenised offsets resolve to {row['computed']} at 1440x900; they shipped at {expected}")


# --------------------------------------------------------------- a table keeps its columns at 430
#: The pages that DRAW a table, and the one the roster is measured on.
TABLE_PAGES = ("dashboard", "players")


@pytest.mark.parametrize("page", TABLE_PAGES)
def test_a_table_keeps_its_columns_and_the_card_carries_the_scroll(measured, page):
    """At 430 the table takes its natural width, its rows stay ONE line, and `.tbl` scrolls.

    ``table`` is ``width: 100%``: without the phone rule every column gives up width, so the
    dashboard's server row wrapped its mission to three lines and its name to two — a 192px row in a
    402px card. The rule gives the table its own width, the card's scroll box carries it, and the row
    falls back to one line.
    """
    row = _row(measured, page, 430)
    assert row["tables"], f"{page}@430: the page draws no table to measure"
    for table in row["tables"]:
        assert table["minWidth"] == "max-content", (
            f"{page}@430: the table is `{table['minWidth']}`, so its columns give up width")
        assert table["scroll"] > table["client"], (
            f"{page}@430: the card is not scrolling the table ({table['client']}/"
            f"{table['scroll']}) — a 402px card cannot hold the natural width")
        assert table["maxRowH"] <= ONE_LINE, (
            f"{page}@430: the tallest row is {table['maxRowH']}px — a cell still wraps")


@pytest.mark.parametrize("page", TABLE_PAGES)
def test_the_table_rule_does_not_reach_above_the_breakpoint(measured, page):
    """1440 and 900 are untouched: no natural width, and no table drawn wider than it shipped.

    At 1440 the desktop card fits the table outright (``client == scroll``); at 900 the card is
    narrower than the table's own content, which is the shipped behaviour and stays it — what must
    not appear at either width is the phone block's ``min-width: max-content``.
    """
    for width in (1440, 900):
        row = _row(measured, page, width)
        assert row["tables"], f"{page}@{width}: the page draws no table to measure"
        for table in row["tables"]:
            assert table["minWidth"] != "max-content", \
                f"{page}@{width}: the phone rule reaches the desktop layout"
    desktop = _row(measured, page, 1440)["tables"]
    for table in desktop:
        assert table["client"] == table["scroll"] == table["tableW"], (
            f"1440: the table is {table['tableW']}px in a {table['client']}px card "
            f"(scroll {table['scroll']})")


# ---------------------------------------------------------------------------- the menu control
@pytest.mark.parametrize("page", PAGES)
def test_the_menu_control_is_drawn_only_at_the_phone_width(measured, page):
    """Above the breakpoint there is no control at all; at 430 it is drawn, named and closed."""
    for width in (1440, 900):
        row = _row(measured, page, width)
        assert row["toggle"]["drawn"] is False, f"{page}@{width}: the drawer's control is in the bar"
        box = row["toggle"]["box"]
        assert box is None or (box["w"] == 0 and box["h"] == 0), \
            f"{page}@{width}: the control takes up a box: {box}"
    phone = _row(measured, page, 430)
    assert phone["toggle"]["drawn"] is True, f"{page}@430: no menu control"
    assert phone["toggle"]["name"], f"{page}@430: the control has no accessible name"
    assert phone["toggle"]["expanded"] == "false", f"{page}@430: the closed control claims to be open"


@pytest.mark.parametrize("page", PAGES)
def test_the_phone_bar_keeps_every_cluster_on_screen(measured, page):
    """Nothing is dropped at 430: the counts, the identity, the language pill and the theme pair."""
    row = _row(measured, page, 430)
    for cluster, on_screen in row["clusters"].items():
        assert on_screen is True, f"{page}@430: the {cluster} cluster is not on screen"


# ---------------------------------------------------------------- the banner's link wears its ink

@pytest.mark.parametrize("page", PAGES)
def test_a_banner_link_wears_the_banner_ink_at_the_phone_width(measured, page):
    """The banner's link resolves to the banner's colour, not the console's generic link ink.

    Measured on a banner built beside the page: the item's colour comes from the banner's own tone
    (``--text`` here), the plain link outside it is the sheet's ``--link``, and the link inside the
    box must match the FIRST of the two, with no underline at rest.
    """
    banner = _row(measured, page, 430)["banner"]
    assert banner["plainColor"] != banner["bannerColor"], \
        "the probe cannot tell the banner's ink from the generic link ink"
    assert banner["linkColor"] == banner["bannerColor"], (
        f"{page}@430: a banner link is {banner['linkColor']}, not the banner's {banner['bannerColor']}")
    assert banner["linkColor"] == banner["itemColor"], \
        f"{page}@430: a banner link is not the item's own ink ({banner['itemColor']})"
    assert banner["underline"] == "none", "a banner link is underlined at rest"
    assert banner["overflow"] <= 0, f"{page}@430: the banner overflows its box by {banner['overflow']}px"


# ------------------------------------------------------------------- no sideways scroll at 430
@pytest.mark.parametrize("page", PAGES)
def test_no_console_page_scrolls_sideways_at_the_phone_width(measured, page):
    """The document is exactly as wide as the viewport, on both the neutral and the heavy page."""
    row = _row(measured, page, 430)
    assert row["doc"]["innerW"] == 430, row["doc"]
    assert row["doc"]["clientW"] == row["doc"]["innerW"], f"{page}@430: {row['doc']}"
    assert row["doc"]["scrollW"] == row["doc"]["innerW"], \
        f"{page}@430: the page is {row['doc']['scrollW']}px wide in a {row['doc']['innerW']}px viewport"


# ------------------------------------------------------------------------------ pressing it

@pytest.mark.parametrize("page", PAGES)
def test_the_drawer_opens_carries_every_entry_and_closes(measured, page):
    """One press opens the panel, all of the rail is in it, Escape and the scrim both close it."""
    _rows, drawer = measured
    report = drawer[page]
    closed, opened = report["closed"], report["opened"]

    # closed: off canvas, hidden, and NO entry is reachable (that is what `visibility` buys)
    assert closed["open"] is False and closed["expanded"] == "false"
    assert closed["visibility"] == "hidden", f"{page}@430: the closed panel is still visible"
    assert closed["navShown"] == 0, f"{page}@430: {closed['navShown']} links are reachable while closed"
    assert closed["scrimOpacity"] == 0

    # open: in from the left edge, under the bar, over the page, with every entry drawn
    assert opened["open"] is True and opened["expanded"] == "true"
    assert opened["visibility"] == "visible"
    assert opened["panel"]["x"] == 0, f"{page}@430: the panel is at x={opened['panel']['x']}"
    assert opened["panel"]["y"] == 94, f"{page}@430: the panel starts at y={opened['panel']['y']}"
    assert opened["panel"]["w"] >= 200, f"{page}@430: the panel is {opened['panel']['w']}px wide"
    assert opened["panel"]["b"] == 844, f"{page}@430: the panel stops at {opened['panel']['b']}"
    assert opened["scrimOpacity"] == 1
    entries = _row(measured, page, 430)["navEntries"]
    assert entries >= 12, f"{page}@430: the rail holds only {entries} entries"
    assert opened["navShown"] == entries, (
        f"{page}@430: {opened['navShown']} of the rail's {entries} entries became reachable")
    assert report["list"]["scrollH"] >= report["list"]["clientH"], \
        "the rail's list is not the panel's own scroll box"

    # and both exits work: Escape, then a press on the scrim
    assert report["escaped"]["open"] is False and report["escaped"]["expanded"] == "false"
    assert report["escaped"]["visibility"] == "hidden"
    assert report["rescrimmed"]["open"] is False


@pytest.mark.parametrize("page", PAGES)
def test_with_scripting_off_the_rail_goes_back_into_the_flow(measured, page):
    """The drawer's cost, paid: a page that cannot open the panel has ALL of the rail in the flow.

    ``rail-noscript.css`` is the `<noscript>` fallback — the bar first, then the rail as a bounded
    band under it, then the page. The control is not drawn (it would open nothing) and every entry
    is on screen, so no phone loses the console's only navigation.
    """
    _rows, drawer = measured
    blind = drawer[page]["noscript"]
    assert blind["position"] == "static", \
        f"{page}@430 without scripting: the rail is still off canvas ({blind['position']})"
    assert blind["toggleDrawn"] is False, "the menu control is drawn where it can open nothing"
    assert blind["rail"]["y"] == 94, f"{page}@430 without scripting: the rail starts at {blind['rail']}"
    assert blind["rail"]["w"] == 430, f"{page}@430 without scripting: the rail is {blind['rail']['w']}px"
    assert blind["topH"] == "94px" and blind["railH"] == "50vh", \
        f"the fallback declares its own rail height: {blind['topH']} / {blind['railH']}"
    entries = _row(measured, page, 430)["navEntries"]
    assert blind["navShown"] == entries, (
        f"{page}@430 without scripting: {blind['navShown']} of {entries} entries are drawn")
    assert blind["doc"]["scrollW"] == blind["doc"]["clientW"], \
        f"{page}@430 without scripting: the page scrolls sideways ({blind['doc']})"
