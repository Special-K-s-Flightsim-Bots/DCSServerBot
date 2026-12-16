"""The public site's squadrons: the list in both layouts, and one squadron's page.

WHAT THIS SUITE PINS
--------------------
* the list route answers a served site, and draws the layout the site STORES — cards or the dense
  table — with the other branch absent, so a template that always draws one of them cannot pass;
* a site that stores no ``layout:`` key renders the shipped default (cards), never a blank page;
* the list's two control rows belong to the table: ``?by=`` re-orders it (an unknown value falls
  back to campaign points) and ``?server=`` narrows it to one of the site's servers (a name that is
  not this site's falls back to the whole site), each link carrying the other parameter; the cards
  layout renders neither row and ignores both parameters;
* a site block that names an unknown page id, or a layout the page does not offer, is refused at
  STARTUP with the offending key in the message;
* one squadron's page answers 200 for a squadron of this site and the site's not-found page for an
  id that is not one of them — including a squadron of another site, which no site serves;
* the roster lists only members with a row on THIS site's servers: a member who flew only on
  another site's server is absent from it;
* every squadron is in the list, flown or not: the read LEFT JOINs both sides, ``members`` is the
  roster size and ``active_members`` the flown-here subset, and a zero-member squadron draws its
  name and its 0 — in both layouts, and on its own page;
* an empty site renders one sentence, not an empty table and not an empty grid;
* a squadron's mark is printed only when ``image_url`` is an absolute ``http(s)`` URL: a
  ``javascript:``, ``data:``, protocol-relative or non-URL value draws the monogram instead, in the
  cards, the table and one squadron's masthead, while an ``https`` and an ``http`` address do reach
  the ``<img src>``;
* a database without the CreditSystem tables renders the same empty sentence as an empty site, off
  ONE pool connection — the whole list render opens one connection, not two;
* the ship is opt-in: ``squadrons`` is one of :data:`sites.OPTIONAL_NAV_IDS`, and the site's menu
  entry is the ONLY switch that serves the page — a site whose ``nav`` does not name it answers the
  not-found page and carries no bar entry, and a site whose ``nav`` names it serves both.

Every figure is the stub pool's sentinel for the requested scope, so a figure the read never
returned cannot be on the page and a narrowed figure cannot be the whole site's.
"""
from __future__ import annotations

import re
import types

import pytest

from conftest import asgi_client, create_app, install_shell
from core.utils.helper import ThreadSafeDict
from services.webservice import mount, site_pages, site_reads, sites
from services.webservice.pages import site_squads

#: the two sites every pin builds: the root site (the untagged server) and a group's.
SERVERS_YAML = """\
Root-1:
  port: 10308
Root-2:
  port: 10309
Group-1:
  managed_by:
    - 5th Guards
"""

#: one member per (ucid, server it flew on): name, playtime seconds, takeoffs, kills, deaths, stamp.
MEMBERS: dict[str, dict] = {
    "u-root-1": {"name": "Root One", "server": "Root-1", "playtime": 300 * 3600,
                 "takeoffs": 412, "kills": 813, "deaths": 300,
                 "last_seen": "2026-11-20T10:00:00+00:00"},
    "u-root-2": {"name": "Root Two", "server": "Root-2", "playtime": 100 * 3600,
                 "takeoffs": 141, "kills": 88, "deaths": 80,
                 "last_seen": "2026-11-19T08:30:00+00:00"},
    "u-root-3": {"name": "Root Three", "server": "Root-1", "playtime": 50 * 3600,
                 "takeoffs": 74, "kills": 0, "deaths": 0,
                 "last_seen": "2026-11-01T21:00:00+00:00"},
    "u-root-4": {"name": "Root Four", "server": "Root-2", "playtime": 20 * 3600,
                 "takeoffs": 30, "kills": 10, "deaths": 20,
                 "last_seen": "2026-11-02T21:00:00+00:00"},
    "u-root-5": {"name": "Root Five", "server": "Root-2", "playtime": 10 * 3600,
                 "takeoffs": 12, "kills": 4, "deaths": 8,
                 "last_seen": "2026-11-03T21:00:00+00:00"},
    "u-root-6": {"name": "Root Six", "server": "Root-1", "playtime": 5 * 3600,
                 "takeoffs": 6, "kills": 1, "deaths": 2,
                 "last_seen": "2026-11-04T21:00:00+00:00"},
    "u-elsewhere": {"name": "Elsewhere", "server": "Group-1", "playtime": 900 * 3600,
                    "takeoffs": 900, "kills": 900, "deaths": 100,
                    "last_seen": "2026-11-21T12:00:00+00:00"},
    "u-group-1": {"name": "Group One", "server": "Group-1", "playtime": 222 * 3600,
                  "takeoffs": 222, "kills": 222, "deaths": 111,
                  "last_seen": "2026-11-18T09:00:00+00:00"},
}

#: the squadrons the stub answers, with the members they hold and the credits those members earned.
SQUADRONS: list[dict] = [
    {"id": 1, "name": "303rd Fighter Wing", "description": "Standing night wing.",
     "image_url": "", "members": ["u-root-1", "u-root-2", "u-elsewhere"],
     "credits": {"u-root-1": 300, "u-root-2": 200, "u-elsewhere": 900}, "rating": 38.42},
    {"id": 2, "name": "Night Owls", "description": "Late-shift transport outfit.",
     "image_url": "", "members": ["u-root-3", "u-root-4", "u-root-5", "u-root-6"],
     "credits": {"u-root-3": 60, "u-root-4": 25, "u-root-5": 15}, "rating": None},
]

#: a squadron whose members exist but every one of them flew on ANOTHER site's server only.
ELSEWHERE_SQUADRON: dict = {
    "id": 3, "name": "Group Only", "description": "Flies on the group's server alone.",
    "image_url": "", "members": ["u-group-1"], "credits": {"u-group-1": 500}, "rating": 30.0,
}

#: a squadron with no members at all: the newly created one that needs sign-ups.
EMPTY_SQUADRON: dict = {
    "id": 4, "name": "New Wing", "description": "Recruiting.",
    "image_url": "", "members": [], "credits": {}, "rating": None,
}

#: the beta :func:`site_reads.squadrons` reads its combined rating with when the competitive plugin
#: is absent from this process; the stub inverts the formula with it.
BETA = 25.0 / 6.0


# --------------------------------------------------------------------------- doubles

class _Cursor:
    def __init__(self, pool):
        self._pool = pool
        self._rows = iter(())

    async def execute(self, statement, params=None):
        self._pool.calls.append((statement, params))
        self._rows = iter(self._pool.answer(statement, params))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._rows)
        except StopIteration:
            raise StopAsyncIteration from None


class _Connection:
    def __init__(self, pool):
        self._pool = pool

    def cursor(self, **_kwargs):
        return _Cursor(self._pool)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class StubPool:
    """A pool that answers the squadron reads for the servers the request is scoped to."""

    def __init__(self, squadrons=None, present=True):
        self.calls: list[tuple[str, dict]] = []
        self.squadrons: list[dict] = list(SQUADRONS if squadrons is None else squadrons)
        #: whether the CreditSystem plugin's tables (and the event stream) exist in this database
        self.present = present
        #: how many pool connections the render under test opened
        self.connections = 0

    def connection(self):
        self.connections += 1
        return _Connection(self)

    def _scope(self, params) -> list[str]:
        return list((params or {}).get("servers") or ())

    def _scoped(self, squadron: dict, servers: list[str]) -> list[str]:
        return [ucid for ucid in squadron["members"]
                if MEMBERS.get(ucid, {}).get("server") in servers]

    def answer(self, statement, params):
        if "to_regclass" in statement:
            return [{"present": self.present}]
        servers = self._scope(params)
        if "FROM members mb" in statement:
            wanted = int((params or {}).get("squadron_id") or 0)
            squadron = next((row for row in self.squadrons if row["id"] == wanted), None)
            if squadron is None:
                return []
            return [{"ucid": ucid, "name": MEMBERS[ucid]["name"],
                     "last_seen": MEMBERS[ucid]["last_seen"],
                     "playtime": MEMBERS[ucid]["playtime"],
                     "takeoffs": MEMBERS[ucid]["takeoffs"],
                     "kills": MEMBERS[ucid]["kills"],
                     "deaths": MEMBERS[ucid]["deaths"]}
                    for ucid in self._scoped(squadron, servers)]
        if "AS campaign_points" in statement:
            return [{"squadron_id": row["id"],
                     "campaign_points": sum(row["credits"].get(ucid, 0)
                                            for ucid in self._scoped(row, servers))}
                    for row in self.squadrons]
        if "LEFT JOIN trueskill" in statement:
            rated = []
            for row in self.squadrons:
                members = len(self._scoped(row, servers))
                if not members or row["rating"] is None:
                    continue
                rated.append({"squadron_id": row["id"], "members": members,
                              "mu_total": members * (row["rating"] + 3.0 * BETA),
                              "sigma_sq_total": 0.0})
            return rated
        if "FROM credits cr" in statement:
            wanted = set((params or {}).get("ucids") or ())
            return [{"ucid": ucid, "points": points}
                    for row in self.squadrons
                    for ucid, points in row["credits"].items()
                    if ucid in wanted and MEMBERS[ucid]["server"] in servers]
        if "FROM missionstats mst" in statement:
            return []
        if "WITH site_players AS" in statement:
            # the read's LEFT JOINs: every squadron is a row, ``members`` its roster size and
            # ``active_members`` the subset that flew on the servers in scope
            return [{"id": row["id"], "name": row["name"],
                     "description": row["description"], "image_url": row["image_url"],
                     "members": len(row["members"]),
                     "active_members": len(self._scoped(row, servers))}
                    for row in self.squadrons]
        return []


class StubBus:
    """The in-process service bus: a pool and the live server registry the site reads."""

    def __init__(self, pool=None, servers=None):
        self.apool = pool or StubPool()
        self.servers = _registry(*(servers or default_servers()))


def _server(name, managed_by=None):
    locals_ = {} if managed_by is None else {"managed_by": [managed_by]}
    return types.SimpleNamespace(name=name, locals=locals_, status=None, players={})


def _registry(*servers) -> ThreadSafeDict:
    return ThreadSafeDict({server.name: server for server in servers})


def default_servers():
    return (_server("Root-1"), _server("Root-2"), _server("Group-1", "5th Guards"))


@pytest.fixture
def bus():
    """Install a stub ``ServiceBus`` singleton for the duration of one test."""
    from core.services.registry import ServiceRegistry
    from services.servicebus import ServiceBus

    previous = ServiceRegistry._singletons.get(ServiceBus)
    stub = StubBus()
    ServiceRegistry._singletons[ServiceBus] = stub
    # the site reads the WEBSERVICE's pool, so this test serves it from the stub bus's own
    from services.webservice import db_pool
    previous_pool = db_pool._pool
    db_pool._pool = types.SimpleNamespace(connection=lambda: stub.apool.connection())
    try:
        yield stub
    finally:
        db_pool._pool = previous_pool
        if previous is None:
            ServiceRegistry._singletons.pop(ServiceBus, None)
        else:
            ServiceRegistry._singletons[ServiceBus] = previous


@pytest.fixture(autouse=True)
def restore_console_mount():
    """``mount``'s prefix is process state; a site install must not leak into the next test."""
    saved = mount._PREFIX
    try:
        yield
    finally:
        mount._PREFIX = saved


@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / "servers.yaml").write_text(SERVERS_YAML, encoding="utf-8")
    return tmp_path


#: the menu a site in this suite offers. ``carrier`` and ``squadrons`` are the two ids a site is not
#: born with (:data:`sites.OPTIONAL_NAV_IDS`), and the menu tick is what serves the page — so a site
#: that walks a squadron route has to ask for it by name.
SERVED_NAV: list[str] = ["overview", "leaderboard", "players", "servers", "squadrons"]

#: the menu a site offers when it does not want the squadron pages: the shipped default
#: (:data:`sites.DEFAULT_NAV`), which carries every page a site is born with and neither opt-in one.
UNASKED_NAV: list[str] = ["overview", "leaderboard", "players", "servers"]


def site_config(**overrides):
    """The two sites every pin builds, with the root site's own keys overridable."""
    root = {"slug": "", "branding": {"title": "Root Site"}, "nav": list(SERVED_NAV)}
    root.update(overrides.get("root") or {})
    group = {"slug": "group1", "group_role": "5th Guards",
             "branding": {"title": "5th Guards"}}
    group.update(overrides.get("group1") or {})
    return {"sites": {"root": root, "group1": group}}


def build(config_dir, config=None):
    """The real shell, from the production factory, with the sites configured."""
    app = create_app()
    registrar = install_shell(app, node=types.SimpleNamespace(master=True,
                                                             config_dir=str(config_dir)),
                              config=config or site_config())
    return app, registrar


def _cards(text: str) -> bool:
    return 'class="sq-cards"' in text and 'class="sq-card"' in text


def _table(text: str) -> bool:
    return '<table class="tbl">' in text


# ------------------------------------------------------------------- the list: both layouts

@pytest.mark.asyncio
async def test_the_list_answers_a_served_site_and_draws_the_cards_layout(bus, config_dir):
    """A site that stores ``cards`` renders the grid, its figures and the roster link."""
    app, _ = build(config_dir, site_config(root={"layout": {"squadrons": "cards"}}))
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
    assert page.status_code == 200
    assert _cards(page.text), "the cards layout drew no card"
    assert not _table(page.text), "the cards layout drew the table as well"
    assert "303rd Fighter Wing" in page.text
    assert "38.42" in page.text, "the rated squadron's figure is not on its card"
    assert f'href="{site_pages.SQUADRON_PATH}/1"' in page.text, "a card does not link to its page"


@pytest.mark.asyncio
async def test_the_list_storing_list_draws_the_table_and_no_card(bus, config_dir):
    """BOTH directions: the table branch must not also draw the grid, and the reverse."""
    app, _ = build(config_dir, site_config(root={"layout": {"squadrons": "list"}}))
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
    assert page.status_code == 200
    assert _table(page.text), "the list layout drew no table"
    assert not _cards(page.text), "the list layout drew the cards as well"
    assert '<th class="rk">#</th>' in page.text
    assert 'class="medal m1"' in page.text, "the leader wears no medal"


@pytest.mark.asyncio
async def test_a_site_storing_no_layout_key_renders_the_shipped_default(bus, config_dir):
    """Absent key means cards — the shipped default, not a blank page."""
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
    assert page.status_code == 200
    assert _cards(page.text), "a site with no layout: key rendered no card"
    assert "303rd Fighter Wing" in page.text


# ------------------------------------------------------------------- the config key's refusals

def test_an_unknown_page_id_in_the_layout_map_is_refused_at_startup(config_dir):
    with pytest.raises(sites.SiteConfigError) as refusal:
        build(config_dir, site_config(root={"layout": {"servers": "cards"}}))
    message = str(refusal.value)
    assert "layout" in message and "servers" in message, message


def test_a_layout_the_page_does_not_offer_is_refused_at_startup(config_dir):
    with pytest.raises(sites.SiteConfigError) as refusal:
        build(config_dir, site_config(root={"layout": {"squadrons": "grid"}}))
    message = str(refusal.value)
    assert "layout" in message and "grid" in message, message


def test_the_parser_reads_the_stored_layout_and_defaults_the_absent_one():
    absent = sites.parse_sites({"root": {}}).root
    assert absent is not None
    assert absent.page_layout("squadrons") == "cards"
    declared = sites.parse_sites({"root": {"layout": {"squadrons": "list"}}}).root
    assert declared is not None
    assert declared.page_layout("squadrons") == "list"
    # the context a page reads carries the same answer
    assert declared.context().page_layout("squadrons") == "list"


# ------------------------------------------------------------------- the list's two controls

def _page(text: str) -> str:
    """The served document without its cache-busting ``?v=<digits>`` asset versions.

    Every script and sheet address carries one, so a bare figure search (``"500" not in body``) can
    match a version number instead of the page's own data.
    """
    return re.sub(r"\?v=\d+", "", text)


def _body(text: str) -> str:
    """The page without its top bar, so a nav label cannot be read as a control."""
    return _page(text).split("</header>", 1)[-1]


def _rank_row(text: str) -> list[str]:
    """The squadron names in the order the table prints them."""
    body = _body(text)
    return re.findall(r'<span class="nm">([^<]+)</span>', body)


@pytest.mark.asyncio
async def test_the_rank_control_reorders_the_list_and_an_unknown_value_falls_back(bus, config_dir):
    app, _ = build(config_dir, site_config(root={"layout": {"squadrons": "list"}}))
    async with asgi_client(app) as http:
        points = await http.get(site_pages.SQUADRON_PATH)
        members = await http.get(f"{site_pages.SQUADRON_PATH}?by=members")
        rated = await http.get(f"{site_pages.SQUADRON_PATH}?by=rating")
        garbage = await http.get(f"{site_pages.SQUADRON_PATH}?by=nonsense")
    # the site's own figures: 303rd 500 points / 3-pilot roster / 38.42; Night Owls 100 / 4 / none
    assert _rank_row(points.text) == ["303rd Fighter Wing", "Night Owls"]
    assert _rank_row(members.text) == ["Night Owls", "303rd Fighter Wing"], \
        "the members order is not the roster size's"
    # a squadron with no rating never outranks a rated one
    assert _rank_row(rated.text) == ["303rd Fighter Wing", "Night Owls"]
    assert _rank_row(garbage.text) == _rank_row(points.text), \
        "an unknown order did not fall back to campaign points"
    assert '<a href="' in garbage.text
    assert re.search(r'class="on" aria-current="true">Campaign points<', garbage.text), \
        "the control does not show campaign points as the chosen order"


@pytest.mark.asyncio
async def test_the_rank_control_orders_by_rating_with_an_unrated_squadron_last(bus, config_dir):
    """A rated squadron below zero still outranks an UNRATED one, which sorts last."""
    pool = StubPool(squadrons=SQUADRONS + [
        {"id": 4, "name": "Aardvark Wing", "description": "Unrated, but busy.",
         "image_url": "", "members": ["u-root-2"], "credits": {"u-root-2": 9999}, "rating": None},
        {"id": 5, "name": "Rusty Wing", "description": "Rated, and rated low.",
         "image_url": "", "members": ["u-root-2"], "credits": {"u-root-2": 10}, "rating": -2.5}])
    bus.apool = pool
    app, _ = build(config_dir, site_config(root={"layout": {"squadrons": "list"}}))
    async with asgi_client(app) as http:
        points = await http.get(site_pages.SQUADRON_PATH)
        rated = await http.get(f"{site_pages.SQUADRON_PATH}?by=rating")
    assert _rank_row(points.text)[0] == "Aardvark Wing", "campaign points do not lead the default order"
    # every rated squadron first (a NEGATIVE rating included), then the unrated ones by name
    assert _rank_row(rated.text) == ["303rd Fighter Wing", "Rusty Wing", "Aardvark Wing",
                                     "Night Owls"], "an unrated squadron outranked a rated one"


@pytest.mark.asyncio
async def test_the_server_control_narrows_the_figures_and_an_unknown_name_falls_back(bus, config_dir):
    app, _ = build(config_dir, site_config(root={"layout": {"squadrons": "list"}}))
    async with asgi_client(app) as http:
        whole = await http.get(site_pages.SQUADRON_PATH)
        narrowed = await http.get(f"{site_pages.SQUADRON_PATH}?server=Root-1")
        elsewhere = await http.get(f"{site_pages.SQUADRON_PATH}?server=Group-1")
        unknown = await http.get(f"{site_pages.SQUADRON_PATH}?server=Not-Mine")
    # the whole site: 303rd has a 3-pilot roster and 500 points, Night Owls 3 and 100
    assert ">3<" in _body(whole.text) and "500" in _page(whole.text)
    # Root-1 alone: 303rd keeps its 3-pilot roster and 300 points; the roster is not server-scoped
    narrowed_body = _body(narrowed.text)
    assert "300" in narrowed_body, "the narrowed campaign points are not the server's"
    assert "500" not in narrowed_body, "the whole site's figure survived the server scope"
    assert re.search(r'<td class="r">3</td>\s*<td class="r ranked">300</td>', narrowed_body), \
        "the narrowed row does not carry the roster size and the server's points"
    # a server of ANOTHER site is not this site's: the whole site is rendered
    assert _rank_row(elsewhere.text) == _rank_row(whole.text)
    assert _rank_row(unknown.text) == _rank_row(whole.text)
    assert re.search(r'class="on" aria-current="true">All servers<', unknown.text), \
        "the control does not show the whole site as chosen"


@pytest.mark.asyncio
async def test_the_list_renders_both_control_rows_and_the_cards_layout_renders_neither(bus, config_dir):
    listed, _ = build(config_dir, site_config(root={"layout": {"squadrons": "list"}}))
    async with asgi_client(listed) as http:
        table = await http.get(f"{site_pages.SQUADRON_PATH}?server=Root-1")
    body = _body(table.text)
    assert "ctlrows" in body, "the list layout drew no control row"
    assert "Rank by" in body and "Server" in body, "one of the two control rows is missing"
    # every link carries the OTHER parameter: a rank link keeps the server, a server link the rank
    assert "by=rating&amp;server=Root-1" in body or "by=rating&server=Root-1" in body
    assert "by=campaign_points&amp;server=Root-2" in body or \
           "by=campaign_points&server=Root-2" in body

    carded, _ = build(config_dir, site_config(root={"layout": {"squadrons": "cards"}}))
    async with asgi_client(carded) as http:
        cards = await http.get(f"{site_pages.SQUADRON_PATH}?by=members&server=Root-1")
    assert "ctlrows" not in _body(cards.text), "the cards layout drew the list's control rows"
    assert "500" in _page(cards.text), "a URL narrowed the cards layout, which has one order"


# ------------------------------------------------------- every squadron is listed

#: the root site's server set, for the read called directly rather than through a page.
SITE = types.SimpleNamespace(servers=["Root-1", "Root-2"])


def test_the_list_statement_left_joins_both_sides():
    """THE MECHANISM: neither the roster nor the site's pilots may narrow the row set.

    A pin on the answer alone cannot see this — the stub answers whatever it is asked — so the
    statement itself is pinned: an INNER JOIN here silently drops the squadrons that need sign-ups.
    """
    statement = site_reads._SQUADRON_SQL
    assert "LEFT JOIN squadron_members" in statement
    assert "LEFT JOIN site_players" in statement
    assert "JOIN squadron_members" not in statement.replace("LEFT JOIN squadron_members", "")
    assert "COUNT(DISTINCT sm.player_ucid) AS members" in statement
    assert "COUNT(DISTINCT sp.player_ucid) AS active_members" in statement


@pytest.mark.asyncio
async def test_a_squadron_with_no_members_is_listed_with_zero_members():
    """A newly created squadron has no roster; it is a row with 0 members, 0 points, no rating."""
    pool = StubPool(squadrons=[EMPTY_SQUADRON])
    rows = await site_reads.squadrons(SITE, pool)
    assert [row["name"] for row in rows] == ["New Wing"]
    assert rows[0]["members"] == 0
    assert rows[0]["active_members"] == 0
    assert rows[0]["campaign_points"] == 0
    assert rows[0]["rating"] is None


@pytest.mark.asyncio
async def test_a_squadron_whose_members_never_flew_here_keeps_its_roster_size():
    """The roster is every member; ``active_members`` is the flown-here subset, 0 here."""
    pool = StubPool(squadrons=[ELSEWHERE_SQUADRON])
    rows = await site_reads.squadrons(SITE, pool)
    assert [row["name"] for row in rows] == ["Group Only"]
    assert rows[0]["members"] == 1
    assert rows[0]["active_members"] == 0
    assert rows[0]["campaign_points"] == 0
    assert rows[0]["rating"] is None


@pytest.mark.asyncio
async def test_a_squadron_with_active_members_reports_both_numbers():
    """The case that worked before: roster size and the flown-here subset are both stated."""
    pool = StubPool(squadrons=SQUADRONS)
    rows = {row["name"]: row for row in await site_reads.squadrons(SITE, pool)}
    assert rows["303rd Fighter Wing"]["members"] == 3
    assert rows["303rd Fighter Wing"]["active_members"] == 2


@pytest.mark.asyncio
async def test_both_layouts_render_a_zero_member_squadrons_name(bus, config_dir):
    """The list drops no squadron: a 0-member row draws its name and its 0, in both layouts."""
    bus.apool = StubPool(squadrons=[EMPTY_SQUADRON])
    for layout, figure in (("cards", '<span class="v">0</span>'),
                           ("list", '<td class="r">0</td>')):
        app, _ = build(config_dir, site_config(root={"layout": {"squadrons": layout}}))
        async with asgi_client(app) as http:
            page = await http.get(site_pages.SQUADRON_PATH)
        assert page.status_code == 200
        assert "New Wing" in page.text, f"the {layout} layout dropped the zero-member squadron"
        assert figure in _body(page.text), f"the {layout} layout printed no 0 members"
        assert "—" in _body(page.text), "the zero-member squadron was given a rating"


# ------------------------------------------------------------------- one squadron's page

@pytest.mark.asyncio
async def test_one_squadron_answers_and_an_unknown_id_answers_the_not_found_page(bus, config_dir):
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        page = await http.get(f"{site_pages.SQUADRON_PATH}/1")
        missing = await http.get(f"{site_pages.SQUADRON_PATH}/999")
    assert page.status_code == 200
    assert "303rd Fighter Wing" in page.text
    assert "Squadron · 1 of 2" in page.text, "the masthead does not state the standing"
    assert "500" in page.text, "the campaign points figure is not on the masthead"
    assert missing.status_code == 404, "an id this site does not carry answered a page"
    assert site_squads.NOT_FOUND in missing.text


@pytest.mark.asyncio
async def test_a_squadron_whose_members_never_flew_here_is_served_with_an_empty_roster(bus, config_dir):
    """The squadron is listed, so its page answers; its roster is empty and its points are zero."""
    bus.apool = StubPool(squadrons=SQUADRONS + [ELSEWHERE_SQUADRON])
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        page = await http.get(f"{site_pages.SQUADRON_PATH}/3")
    assert page.status_code == 200, "a squadron whose members never flew here answered 404"
    assert "Group Only" in page.text
    assert _roster_names(page.text) == [], "a pilot who never flew here reached the roster"
    assert "Group One" not in page.text


@pytest.mark.asyncio
async def test_a_zero_member_squadron_answers_its_own_page(bus, config_dir):
    """A squadron with no roster is served: its name, 0 members, no rating — never a 404."""
    bus.apool = StubPool(squadrons=[EMPTY_SQUADRON])
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        page = await http.get(f"{site_pages.SQUADRON_PATH}/4")
    assert page.status_code == 200, "a zero-member squadron answered 404"
    assert "New Wing" in page.text
    assert _roster_names(page.text) == [], "a roster was invented for a squadron with no members"
    assert "Squadron · 1 of 1" in page.text, "the masthead does not state the standing"


def _roster_names(text: str) -> list[str]:
    """The pilot names the roster TABLE prints, in its own order."""
    body = text.split('class="tbl roster"', 1)[-1].split("</table>", 1)[0]
    cells = re.findall(r'<a class="nm" href="[^"]*">([^<]+)</a>|<span class="nm">([^<]+)</span>', body)
    return [left or right for left, right in cells]


@pytest.mark.asyncio
async def test_the_roster_lists_only_members_who_flew_on_this_site(bus, config_dir):
    """A member of the squadron who only flew on ANOTHER site's server is absent."""
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        page = await http.get(f"{site_pages.SQUADRON_PATH}/1")
    assert _roster_names(page.text) == ["Root One", "Root Two"], _roster_names(page.text)
    # the asset version rides every script and sheet address as `?v=<digits>`: a bare figure search
    # over the whole document would read a digit run out of it, so the addresses are dropped first
    document = re.sub(r"\?v=\d+", "", page.text)
    assert "Elsewhere" not in document, "a pilot who never flew on this site is on the roster"
    assert "900" not in document, "the other site's figures reached this page"
    # the credit split is scoped the same way: 300 and 200, never the 900 earned elsewhere
    assert "300" in document and "200" in document


# ------------------------------------------------------------------- the empty state

@pytest.mark.asyncio
async def test_an_empty_site_renders_one_sentence_and_no_table_or_grid(bus, config_dir):
    bus.apool = StubPool(squadrons=[])
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
    assert page.status_code == 200
    assert site_squads.EMPTY in page.text
    assert not _cards(page.text) and not _table(page.text), \
        "an empty site drew an empty grid or an empty table"


# ------------------------------------------------------------------- the mark on a public page

#: one squadron per ``image_url`` this page may be handed. Each name starts with its own number, so
#: the monogram a hostile row draws is that number — one look tells a monogram from an image.
MARKS: list[dict] = [
    {"id": 1, "name": "101 Hostile", "image_url": "javascript:alert(1)", "monogram": "101"},
    {"id": 2, "name": "202 Hostile", "image_url": "data:image/png;base64,AA", "monogram": "202"},
    {"id": 3, "name": "303 Hostile", "image_url": "//evil.example/x.png", "monogram": "303"},
    {"id": 4, "name": "404 Hostile", "image_url": "not a url", "monogram": "404"},
    {"id": 5, "name": "505 Marked", "image_url": "https://example.com/a.png", "monogram": None},
    {"id": 6, "name": "606 Marked", "image_url": "http://example.com/a.png", "monogram": None},
]


def mark_rows() -> list[dict]:
    """The mark pins' squadrons, each with one member who flew on the root site."""
    return [{**row, "description": "", "members": ["u-root-1"],
             "credits": {"u-root-1": 10}, "rating": None} for row in MARKS]


def _table_marks(text: str) -> dict[str, str]:
    """Each squadron's mark as the list TABLE prints it — the sqmark's inner HTML, by name."""
    pairs = re.findall(r'<span class="sqmark">(.*?)</span><span class="sq-name">'
                       r'<span class="nm">([^<]+)</span>', _body(text))
    return {name: inner for inner, name in pairs}


def _card_marks(text: str) -> dict[str, str]:
    """Each squadron's mark as the CARDS layout prints it — the sqmark's inner HTML, by name."""
    pairs = re.findall(r'<span class="sqmark lg">(.*?)</span>\s*<div class="nm">([^<]+)</div>', text)
    return {name: inner for inner, name in pairs}


def _drawn(marks: dict[str, str]) -> tuple[list[str], list[str]]:
    """The names that drew the monogram and the names that drew an image, from a mark map."""
    monogram = [name for name, inner in marks.items() if not inner.startswith("<img")]
    imaged = [name for name, inner in marks.items() if inner.startswith("<img")]
    return monogram, imaged


@pytest.mark.asyncio
async def test_a_mark_that_is_not_an_http_address_draws_the_monogram_in_the_table(bus, config_dir):
    """``javascript:``, ``data:``, ``//host`` and a bare string draw the monogram; ``http(s)`` does not."""
    bus.apool = StubPool(squadrons=mark_rows())
    app, _ = build(config_dir, site_config(root={"layout": {"squadrons": "list"}}))
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
    assert page.status_code == 200
    marks = _table_marks(page.text)
    assert set(marks) == {row["name"] for row in MARKS}, marks
    monogram, imaged = _drawn(marks)
    assert sorted(monogram) == ["101 Hostile", "202 Hostile", "303 Hostile", "404 Hostile"], monogram
    assert sorted(imaged) == ["505 Marked", "606 Marked"], imaged
    for row in MARKS:
        if row["monogram"] is not None:
            assert marks[row["name"]] == row["monogram"], (row["image_url"], marks[row["name"]])
    assert marks["505 Marked"] == '<img src="https://example.com/a.png" alt="">'
    assert marks["606 Marked"] == '<img src="http://example.com/a.png" alt="">'
    # not one character of a rejected value reaches the page
    for value in ("alert(1)", "javascript:", "base64", "evil.example", "not a url"):
        assert value not in page.text, f"'{value}' reached the page"


@pytest.mark.asyncio
async def test_a_mark_that_is_not_an_http_address_draws_the_monogram_in_the_cards(bus, config_dir):
    """The cards branch obeys the same rule as the table: the page holds one validation, not two."""
    bus.apool = StubPool(squadrons=mark_rows())
    app, _ = build(config_dir, site_config(root={"layout": {"squadrons": "cards"}}))
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
    assert page.status_code == 200
    marks = _card_marks(page.text)
    assert set(marks) == {row["name"] for row in MARKS}, marks
    monogram, imaged = _drawn(marks)
    assert sorted(monogram) == ["101 Hostile", "202 Hostile", "303 Hostile", "404 Hostile"], monogram
    assert sorted(imaged) == ["505 Marked", "606 Marked"], imaged
    for row in MARKS:
        if row["monogram"] is not None:
            assert marks[row["name"]] == row["monogram"], (row["image_url"], marks[row["name"]])
    assert marks["505 Marked"] == '<img src="https://example.com/a.png" alt="">'


@pytest.mark.asyncio
async def test_one_squadrons_masthead_obeys_the_same_mark_rule(bus, config_dir):
    """The detail page's mark is the list's: rejected values draw the monogram, http(s) an image."""
    bus.apool = StubPool(squadrons=mark_rows())
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        hostile = await http.get(f"{site_pages.SQUADRON_PATH}/1")
        marked = await http.get(f"{site_pages.SQUADRON_PATH}/5")
        plain = await http.get(f"{site_pages.SQUADRON_PATH}/6")
    assert hostile.status_code == 200 and marked.status_code == 200 and plain.status_code == 200
    assert '<span class="sqmark lg">101</span>' in hostile.text, \
        "a javascript: mark drew something other than the monogram"
    assert "alert(1)" not in hostile.text
    assert '<span class="sqmark lg"><img src="https://example.com/a.png" alt=""></span>' in marked.text
    assert '<span class="sqmark lg"><img src="http://example.com/a.png" alt=""></span>' in plain.text


# ------------------------------------------------------------------- one connection per render

@pytest.mark.asyncio
async def test_the_list_render_opens_one_pool_connection_and_answers_the_same_page(bus, config_dir):
    """The probe rides the read's own connection: one round trip per window, same HTML."""
    first = StubPool()
    bus.apool = first
    app, _ = build(config_dir, site_config(root={"layout": {"squadrons": "list"}}))
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
    assert page.status_code == 200
    assert first.connections == 1, f"the list render opened {first.connections} pool connections"
    second = StubPool()
    bus.apool = second
    async with asgi_client(app) as http:
        again = await http.get(site_pages.SQUADRON_PATH)
    # THE ANSWER IS CACHED for OVERVIEW_TTLS' window of the read, so a second view inside that
    # window costs no round trip at all: the build is what this pin counts, and the page it answers
    # is the page the build answered.
    assert second.connections == 0, "the window did not spare the second view a round trip"
    assert again.text == page.text, "the pool round trips changed the page's HTML"
    assert _rank_row(page.text) == ["303rd Fighter Wing", "Night Owls"]
    assert "500" in page.text and "100" in page.text


@pytest.mark.asyncio
async def test_an_install_without_the_squadron_tables_renders_the_empty_sentence(bus, config_dir):
    """No ``squadrons`` table: the same sentence an empty site renders, off one connection."""
    pool = StubPool(present=False)
    bus.apool = pool
    app, _ = build(config_dir)
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
    assert page.status_code == 200
    assert site_squads.EMPTY in page.text
    assert not _cards(page.text) and not _table(page.text)
    assert pool.connections == 1, f"the render opened {pool.connections} pool connections"


# ------------------------------------------------------------------- the wiring

def test_the_squadrons_page_is_a_served_nav_page():
    assert "squadrons" in site_pages.SERVED_NAV_IDS
    assert site_pages.SQUADRON_PATH == site_pages.NAV_PATHS["squadrons"]


@pytest.mark.asyncio
async def test_the_menu_entry_renders_only_when_the_site_offers_it(bus, config_dir):
    """The menu tick is the switch: an unasked site serves neither the page nor the entry."""
    app, _ = build(config_dir, config=site_config(root={"nav": list(UNASKED_NAV)}))
    async with asgi_client(app) as http:
        unasked = await http.get("/")
        refused = await http.get(site_pages.SQUADRON_PATH)
    assert f'href="{site_pages.SQUADRON_PATH}"' not in unasked.text, (
        "an unasked bar carries a Squadrons entry")
    assert refused.status_code == 404, "a site that does not name the page served it"

    app, _ = build(config_dir, config=site_config(root={"nav": ["overview", "squadrons"]}))
    async with asgi_client(app) as http:
        page = await http.get(site_pages.SQUADRON_PATH)
        root = await http.get("/")
    assert page.status_code == 200
    assert f'<a href="{site_pages.SQUADRON_PATH}" class="on" aria-current="page">' in page.text
    assert f'href="{site_pages.SQUADRON_PATH}"' in root.text, \
        "the site's menu carries no Squadrons entry"


@pytest.mark.asyncio
async def test_every_squadron_write_route_sends_a_stranger_to_the_sign_in_door(bus, config_dir):
    """The three write routes answer a REDIRECT when nobody is signed in, not a 500.

    These branches run before any read and are the only ones a test can reach without an OAuth
    session, so they are the ones that prove each route builds its redirect at all — a route using a
    name its module never imported answers 500 here.
    """
    app, _ = build(config_dir)
    base = f"{site_pages.SQUADRON_PATH}/1"
    async with asgi_client(app) as http:
        apply_page = await http.get(f"{base}/apply")
        withdraw = await http.post(f"{base}/withdraw")
        manage = await http.get(f"{base}/manage")
    for answer in (apply_page, withdraw, manage):
        assert answer.status_code == 307, answer.text[:200]
        assert answer.headers["location"], "a redirect to the sign-in door carries no target"


# ------------------------------------------------------------------- the CSRF guard on the writes

class _StubAuth:
    """An identity layer that resolves every request as one signed-in pilot."""

    def __init__(self, who):
        self.who = who

    def authenticate(self, request):
        return self.who


def _sign_in(app):
    """Bind one signed-in identity to *app*; the session cookie is what the CSRF guard checks."""
    app.state.webui_auth = _StubAuth(
        types.SimpleNamespace(subject="111222333444555666", backend="discord",
                              roles=frozenset()))
    return app


def _csrf(markup: str) -> str:
    """The CSRF token a rendered form carries."""
    found = re.search(r'name="_csrf_token" value="([^"]*)"', markup)
    assert found is not None, "the form carries no CSRF field"
    return found.group(1)


def _squadron_stubs(monkeypatch, state):
    """Stub every squadron read and write the routes call, recording each write in *state*."""
    calls = {"apply": [], "withdraw": [], "decide": []}
    state["calls"] = calls

    async def my_ucids(_resolved, _db, _subject):
        return ["u-1"]

    async def detail(_resolved, _db, _squadron_id):
        return {"id": 1, "name": "303rd Fighter Wing"}

    async def command(_db, _wanted, _ucids):
        return state.get("command")

    async def mine(_db, _wanted, _ucids):
        return state.get("mine")

    async def apply(db, wanted, ucid, message):
        calls["apply"].append((wanted, ucid, message))
        return 11

    async def player_name(_db, _ucid):
        return ""

    async def withdraw(db, wanted, ucids):
        calls["withdraw"].append((wanted, tuple(ucids)))
        return True

    async def inbox(_db, _wanted):
        return state.get("inbox") or []

    async def decide(db, wanted, application_id, ucid, approve, note, via):
        calls["decide"].append((wanted, application_id, approve))
        return {"id": application_id}

    monkeypatch.setattr(site_reads, "my_ucids", my_ucids)
    monkeypatch.setattr(site_reads, "squadron_detail", detail)
    monkeypatch.setattr(site_reads, "squadron_command", command)
    monkeypatch.setattr(site_reads, "squadron_application_mine", mine)
    monkeypatch.setattr(site_reads, "apply_to_squadron", apply)
    monkeypatch.setattr(site_reads, "player_name", player_name)
    monkeypatch.setattr(site_reads, "withdraw_application", withdraw)
    monkeypatch.setattr(site_reads, "squadron_application_inbox", inbox)
    monkeypatch.setattr(site_reads, "decide_application", decide)
    return calls


@pytest.mark.asyncio
async def test_every_squadron_write_route_refuses_a_post_without_a_csrf_token(bus, config_dir,
                                                                              monkeypatch):
    """A signed-in POST with no token answers 403 and writes nothing, on all three routes."""
    state = {"command": None, "mine": None, "inbox": [{"id": 7, "name": "Pilot"}]}
    calls = _squadron_stubs(monkeypatch, state)
    app = _sign_in(build(config_dir)[0])
    base = f"{site_pages.SQUADRON_PATH}/1"
    async with asgi_client(app) as http:
        apply_box = await http.post(f"{base}/apply", data={"message": "let me in"})
        withdraw_box = await http.post(f"{base}/withdraw")
        manage_box = await http.post(f"{base}/manage",
                                     data={"application_id": "7", "decision": "approve"})
    assert apply_box.status_code == 403, apply_box.text[:200]
    assert withdraw_box.status_code == 403, withdraw_box.text[:200]
    assert manage_box.status_code == 403, manage_box.text[:200]
    assert calls["apply"] == [] and calls["withdraw"] == [] and calls["decide"] == [], \
        "a tokenless POST reached the write"


@pytest.mark.asyncio
async def test_squadron_pages_render_their_forms_and_a_valid_token_still_succeeds(bus, config_dir,
                                                                                  monkeypatch):
    """The GET pages render 200 without a token and each form carries the session's field."""
    state = {"command": None, "mine": None,
             "inbox": [{"id": 7, "name": "Pilot", "status": "pending"}]}
    calls = _squadron_stubs(monkeypatch, state)
    app = _sign_in(build(config_dir)[0])
    base = f"{site_pages.SQUADRON_PATH}/1"
    async with asgi_client(app) as http:
        apply_page = await http.get(f"{base}/apply")
        state["mine"] = {"status": "pending", "created_at": "2026-12-01T09:00:00"}
        detail_page = await http.get(base)
        state["mine"] = None
        state["command"] = {"rank": "CO"}
        manage_page = await http.get(f"{base}/manage")
        assert apply_page.status_code == 200
        assert detail_page.status_code == 200
        assert manage_page.status_code == 200
        apply_token = _csrf(apply_page.text)
        assert _csrf(detail_page.text), "the withdraw form carries no CSRF field"
        manage_token = _csrf(manage_page.text)
        state["command"] = None
        apply_box = await http.post(f"{base}/apply",
                                    data={"_csrf_token": apply_token, "message": "let me in"})
        withdraw_box = await http.post(f"{base}/withdraw",
                                       data={"_csrf_token": apply_token})
        state["command"] = {"rank": "CO"}
        manage_box = await http.post(f"{base}/manage",
                                     data={"_csrf_token": manage_token,
                                           "application_id": "7", "decision": "approve"})
    assert apply_box.status_code == 303, apply_box.text[:200]
    assert withdraw_box.status_code == 303, withdraw_box.text[:200]
    assert manage_box.status_code == 303, manage_box.text[:200]
    assert calls["apply"] == [(1, "u-1", "let me in")]
    assert calls["withdraw"] == [(1, ("u-1",))]
    assert calls["decide"] == [(1, 7, True)]
