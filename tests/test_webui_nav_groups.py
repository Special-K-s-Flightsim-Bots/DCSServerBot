"""The sidebar: four named headings, two pinned entries, one trailing link, a glyph per entry.

Six facts, and none of them is proved by the others:

* the GROUP ORDER and the set are the shell's ONE constant, and the rail renders them in that order;
* an entry whose nav item names NO group is PINNED: drawn above the first heading, in declaration
  order, with no heading of its own — never as a heading with an empty label;
* the public-site link is drawn LAST, below every heading, with none of its own;
* a group whose visible items are all filtered away renders NO heading — an empty heading advertises
  a door that opens on nothing;
* a page naming a group the console does not have is REFUSED when it builds its nav item, and a page
  that names none is accepted as a pinned entry;
* a glyph name the sprite does not carry renders an EMPTY span and never raises — a page added before
  its drawing exists still renders, it just draws nothing;
* every drawn glyph is ``aria-hidden``, because the entry is read by its label.

The group heading carries NO glyph and no icon column: it is a bare label on the rail's own gutter,
closed above by a hairline (``shell.css``, ``.nav .grp``), so nothing in a heading line stands in a
link's column.
"""
from __future__ import annotations

import gettext
import re
import types
from dataclasses import fields
from pathlib import Path

import pytest

from conftest import create_app, install_shell

from services.webservice import i18n, permissions
from services.webservice.pages import dashboard as dashboard_page
from services.webservice.registry import NAV_GROUPS, NavGroup, NavItem

WEBUI = Path(dashboard_page.__file__).parent.parent
TEMPLATES = WEBUI / "templates"
SHELL_CSS = WEBUI / "static" / "shell.css"
LOCALE = Path(dashboard_page.__file__).resolve().parent.parent.parent.parent / "locale"

#: The groups, in the order the rail renders them. ONE list, read off the shell's constant below.
GROUP_ORDER: tuple[str, ...] = ("Control", "Setup", "Data", "Administration")

#: The entries drawn ABOVE every heading, in declaration order.
PINNED_FOR_ADMIN: tuple[str, ...] = ("/", "/statistics")

#: The console's own entries, heading by heading, as the Admin's rail shows them. Enumerated rather
#: than counted: a rail that quietly LOST an entry would pass a length check; the inner order is the
#: order the shell registers the pages in.
GROUPS_FOR_ADMIN: dict[str, tuple[str, ...]] = {
    "Control": ("/nodes", "/fleet", "/players", "/squads", "/bans"),
    "Setup": ("/settings/main/main", "/settings", "/settings/site"),
    "Data": ("/presets", "/music"),
    "Administration": ("/access", "/users", "/audit"),
}

#: The group headings in EVERY shipped language, read from the real ``.mo`` catalogs — never the
#: ``.po``: a fuzzy or dropped entry renders the English msgid and would hide a missing translation.
GROUP_LABELS_BY_LANGUAGE: dict[str, tuple[str, ...]] = {
    "de": ("Steuerung", "Einrichtung", "Daten", "Verwaltung"),
    "es": ("Control", "Configuración", "Datos", "Administración"),
    "ru": ("Управление", "Настройка", "Данные", "Администрирование"),
    "cn": ("控制", "配置", "数据", "管理"),
}

RAIL = re.compile(r'<aside class="side"[^>]*>.*?</aside>', re.S)
ANCHOR = r'<a [^>]*href="{url}"[^>]*>(.*?)</a>'

#: ``shell.css`` with its comments removed — the rules, not the prose that explains them.
SHEET = re.sub(r"/\*.*?\*/", "",
               SHELL_CSS.read_text(encoding="utf-8"), flags=re.S)

#: The entry row's declarations, verbatim. A link label's own rule is NOT part of the heading's
#: change, so it is pinned as a fixed string: an edit that "fixes" a heading cannot quietly move a
#: link's padding, gap or column with it.
NAV_LINK_DECLARATIONS = ("display: flex; align-items: center; gap: 10px; padding: 8px 10px; "
                         "border-radius: var(--radius-s); color: var(--text-2);")


def _rule(selector: str) -> str:
    """The declarations of the FIRST rule whose selector is exactly ``selector``, normalised.

    Whitespace is collapsed so a re-wrap of the block cannot fail the pin; the declaration ORDER and
    every value are still compared verbatim.
    """
    match = re.search(r"(?m)^[ \t]*" + re.escape(selector) + r"[ \t]*\{([^}]*)\}", SHEET)
    assert match, f"shell.css declares no rule for {selector!r}"
    return " ".join(match.group(1).split())


def _rules(selector: str) -> list[str]:
    """The declarations of EVERY rule whose selector is exactly ``selector``, in document order.

    Same normalisation as :func:`_rule`: whitespace collapsed, declaration order and values verbatim.
    """
    bodies = re.findall(r"(?m)^[ \t]*" + re.escape(selector) + r"[ \t]*\{([^}]*)\}", SHEET)
    assert bodies, f"shell.css declares no rule for {selector!r}"
    return [" ".join(body.split()) for body in bodies]


@pytest.fixture(autouse=True)
def music_action_registered(monkeypatch):
    """The console under test runs as an installation with the music read action registered.

    The Data › Music entry is offered only while the music action is registered: this suite imports
    no plugin module, so the registration is stubbed at the same seam the entry reads. The Squadrons
    entry reads its own read action the same way, so both stubs are installed here.
    """
    from core import actions as actions_module

    monkeypatch.setitem(actions_module._ACTIONS, "get_music_radios", lambda *args, **kwargs: None)
    monkeypatch.setitem(actions_module._ACTIONS, "list_squadrons", lambda *args, **kwargs: None)


@pytest.fixture
def console():
    """The console's own shell: the registrar with its own nav items."""
    app = create_app()
    registrar = install_shell(app, node=types.SimpleNamespace(master=True), config={})
    return app, registrar


def _request(app, *, language: str | None = None):
    request = types.SimpleNamespace()
    request.app = app
    request.cookies = {i18n.COOKIE_NAME: language} if language else {}
    request.headers = {}
    request.url = types.SimpleNamespace(path="/", query="")
    return request


def _render(app, rail, *, language: str | None = None) -> str:
    """``base.html`` rendered with this rail and nothing else — the chrome, no page."""
    return i18n.render(_request(app, language=language), "base.html", nav_groups=rail)


def _rail(html: str) -> str:
    match = RAIL.search(html)
    assert match, "base.html rendered no sidebar"
    return match.group(0)


def _nav(html: str) -> str:
    match = re.search(r'<nav class="nav">(.*?)</nav>', _rail(html), re.S)
    assert match, "base.html rendered no nav"
    return match.group(1)


def _anchor(rail: str, url: str) -> str:
    match = re.search(ANCHOR.format(url=re.escape(url)), rail, re.S)
    assert match, f"the rail renders no entry for {url}"
    return match.group(1)


def _headings(rail: str) -> list[str]:
    """The group headings of a rendered rail, in document order, with their markup stripped."""
    return [re.sub(r"<[^>]+>", "", body).strip()
            for body in re.findall(r'<div class="grp"[^>]*>(.*?)</div>', rail, re.S)]


def _drawn(rail: dict) -> list[str]:
    """Every url the rail DRAWS, in draw order: the pinned entries, the groups, the trailing link."""
    urls = [link["url"] for link in rail["pinned"]]
    urls.extend(link["url"] for group in rail["groups"] for link in group["links"])
    if rail["trailing"] is not None:
        urls.append(rail["trailing"]["url"])
    return urls


# ------------------------------------------------------------------- the groups and their order

def test_the_group_set_and_its_order_are_one_constant():
    """The shell declares the groups once, in the order the rail renders them."""
    assert [group.name for group in NAV_GROUPS] == list(GROUP_ORDER)


def test_an_admin_gets_the_pinned_entries_then_the_four_headings_in_order(console):
    """Two entries above every heading, then the four headings with their own entries, in order."""
    app, registrar = console
    rail = dashboard_page.nav_groups(registrar, {"Admin"}, current="/")
    assert [link["url"] for link in rail["pinned"]] == list(PINNED_FOR_ADMIN)
    assert [(group["label"], tuple(link["url"] for link in group["links"]))
            for group in rail["groups"]] == list(GROUPS_FOR_ADMIN.items())
    rendered = _rail(_render(app, rail))
    assert _headings(rendered) == list(GROUP_ORDER)
    # the pinned entries are drawn ABOVE the first heading, and carry no heading of their own
    assert _nav(rendered).index('href="/"') < _nav(rendered).index('class="grp"')
    assert _nav(rendered).index('href="/statistics"') < _nav(rendered).index('class="grp"')


def test_the_rail_partitions_the_registry_with_no_entry_in_two_places(console):
    """Pinning and grouping lose nothing and duplicate nothing: the drawn urls are the nav."""
    _app, registrar = console
    rail = dashboard_page.nav_groups(registrar, {"Admin"}, current="/")
    drawn = _drawn(rail)
    assert sorted(drawn) == sorted(item.url for item in registrar.nav)
    assert len(drawn) == len(set(drawn)), f"an entry is drawn twice: {drawn}"


# --------------------------------------------------------- an empty group renders no heading

def test_a_group_with_nothing_visible_left_is_not_rendered(console):
    """Drive the capability filter until a whole group is empty: its heading must be ABSENT.

    A heading has to go with its last entry rather than head an empty list. The generic invariant is
    asserted over BOTH identities and over a MANAGER (a scope, no role) too: the headings rendered
    are exactly the groups the visible entries name, never one more.
    """
    app, registrar = console
    for roles, manager in (({"Admin"}, False), ({"DCS Admin"}, False), (set(), True)):
        rail = dashboard_page.nav_groups(registrar, roles, current="/", manager=manager)
        offered = permissions.visible_nav(registrar.nav, roles, manager=manager)
        assert [group["label"] for group in rail["groups"]] == \
            [name for name in GROUP_ORDER if any(item.group == name for item in offered)], \
            f"roles {sorted(roles) or '<none>'} (manager={manager}): the headings are not the " \
            f"groups the offered entries name"
        assert all(group["links"] for group in rail["groups"]), \
            "a rendered heading has no entry under it"

    # Drive a group empty the other way — hand the same grouping a nav whose Administration entries
    # are all absent — and the heading must go with its last entry.
    trimmed = types.SimpleNamespace(
        app=registrar.app,
        nav=tuple(item for item in registrar.nav if item.group != "Administration"))
    filtered = dashboard_page.nav_groups(trimmed, {"Admin"}, current="/")
    assert "Administration" not in [group["label"] for group in filtered["groups"]], \
        "a group with no visible entry must not be rendered"
    rendered = _rail(_render(app, filtered))
    assert _headings(rendered) == [group["label"] for group in filtered["groups"]]
    assert ">Administration<" not in rendered


def test_a_viewer_offered_one_page_still_gets_the_pinned_entries_and_no_empty_heading(console):
    """A single visible page must not cost the viewer the front door, nor invent a heading.

    The pinned entries name no heading, so a role that reaches exactly ONE grouped page still draws
    both of them, that page's heading, and nothing else — no heading over an empty list.
    """
    app, registrar = console
    items = tuple(item for item in registrar.nav
                  if item.url in ("/", "/statistics", "/nodes"))
    rail = dashboard_page.nav_groups(types.SimpleNamespace(nav=items), {"Admin"}, current="/")

    assert [link["url"] for link in rail["pinned"]] == list(PINNED_FOR_ADMIN)
    assert [(group["label"], tuple(link["url"] for link in group["links"]))
            for group in rail["groups"]] == [("Control", ("/nodes",))]

    rendered = _rail(_render(app, rail))
    assert _headings(rendered) == ["Control"]
    assert len(re.findall(r'<div class="grp"', rendered)) == 1
    nav = _nav(rendered)
    assert nav.index('href="/"') < nav.index('class="grp"')
    assert nav.index('href="/statistics"') < nav.index('class="grp"')
    assert _anchor(rendered, "/nodes")


def test_no_viewer_at_all_renders_no_heading(console):
    """The floor: a viewer offered nothing gets no heading and no entry at all."""
    app, registrar = console
    rail = dashboard_page.nav_groups(registrar, {"GameMaster"}, current="/")
    assert rail["groups"] == [], "a viewer with no page was given a heading"
    assert rail["pinned"] == [], "a viewer with no page was given the front door"
    assert _headings(_rail(_render(app, rail))) == []
    assert "<a " not in _nav(_render(app, rail))


def test_the_public_site_link_is_drawn_last_with_no_heading_of_its_own(console, monkeypatch):
    """The door that leaves the console sits BELOW every heading, in a new tab, heading-less.

    Its url is resolved per request (an install without a site gets no link at all), which is why it
    is a plain link dict and not a nav item: a heading of its own would be a one-link section.
    """
    from services.webservice import site_pages

    monkeypatch.setattr(site_pages, "public_site_href", lambda app: "/public")
    app, registrar = console
    rail = dashboard_page.nav_groups(registrar, {"Admin"}, current="/")
    assert rail["trailing"] == {"label": dashboard_page.PUBLIC_SITE_LINK, "url": "/public",
                                "glyph": dashboard_page.PUBLIC_SITE_GLYPH, "active": False,
                                "new_tab": True}

    rendered = _rail(_render(app, rail))
    nav = _nav(rendered)
    assert _headings(rendered) == list(GROUP_ORDER), "the trailing link invented a heading"
    assert 'href="/public"' not in nav, "the public-site door is inside the scrolling nav"
    # the door is a SIBLING of the nav, directly after it, still inside the rail aside
    sibling = re.search(r'</nav>\s*<a class="door[^"]*"[^>]*href="/public"[^>]*>.*?</a>', rendered, re.S)
    assert sibling, "the public-site door is not the nav's sibling inside the rail aside"
    assert "<a " not in rendered[sibling.end():rendered.index("</aside>")], \
        "an entry is drawn after the trailing link"
    tag = re.search(r'<a [^>]*href="/public"[^>]*>', rendered)
    assert tag and 'class="door' in tag.group(0)
    assert 'target="_blank"' in tag.group(0) and 'rel="noopener noreferrer"' in tag.group(0)

    monkeypatch.setattr(site_pages, "public_site_href", lambda app: None)
    assert dashboard_page.nav_groups(registrar, {"Admin"}, current="/")["trailing"] is None


# ---------------------------------------------------------------- a group is declared, or refused

def test_an_unknown_group_name_is_refused_loudly():
    """A page naming a group outside the constant must not silently create a fifth heading."""
    with pytest.raises(ValueError) as refused:
        NavItem(label="Ghost", url="/ghost", capability=permissions.PUBLIC,
                group="Extras", glyph="grid")
    message = str(refused.value)
    assert "Extras" in message, "the refusal does not name the group it refused"
    assert "Administration" in message, "the refusal does not name the groups that exist"


def test_an_empty_group_is_accepted_and_means_pinned():
    """An entry with NO group is legal: it is drawn above the first heading, not under one."""
    item = NavItem(label="Ghost", url="/ghost", capability=permissions.PUBLIC, glyph="grid")
    assert item.group == ""
    assert NavItem(label="Ghost", url="/ghost", capability=permissions.PUBLIC, group="",
                   glyph="grid").group == ""


def test_a_nav_item_without_a_glyph_is_refused():
    """Every entry has a glyph: a page cannot ship an entry that draws nothing at all."""
    with pytest.raises(ValueError):
        NavItem(label="Ghost", url="/ghost", capability=permissions.PUBLIC,
                group="Data", glyph="  ")


def test_every_declared_nav_item_has_a_known_group_or_none_and_a_glyph(console):
    """The ratchet over the registry: an ungrouped entry is legal, an UNKNOWN one is not."""
    _app, registrar = console
    known = {group.name for group in NAV_GROUPS}
    offenders = [f"{item.label} ({item.url}) group={item.group!r} glyph={item.glyph!r}"
                 for item in registrar.nav
                 if (item.group and item.group not in known)
                 or not str(item.glyph or "").strip()]
    assert offenders == [], f"nav items with an unknown group or no glyph: {offenders}"


# ------------------------------------------------------------- an unknown glyph renders nothing

def test_an_unknown_glyph_renders_an_empty_span_without_raising(console):
    """A name the sprite does not carry draws NOTHING — no broken image, no tofu box, no exception.

    A heading's ``glyph`` key is a dead input now: the heading carries no span at all, so a name
    there can never reach the document.
    """
    app, _registrar = console
    rail = {"pinned": [], "trailing": None,
            "groups": [{"label": "Data", "glyph": "no_such_group_drawing",
                        "links": [{"label": "Ghost", "url": "/ghost", "active": False,
                                   "glyph": "no_such_drawing"}]}]}
    rendered = _rail(_render(app, rail))

    entry = _anchor(rendered, "/ghost")
    assert entry.startswith('<span class="ic">'), "the entry lost its fixed icon column"
    assert "<svg" not in entry and "<use" not in entry, "an unknown glyph drew something"
    assert "no_such_drawing" not in rendered, "the unknown name leaked into the document"

    match = re.search(r'<div class="grp"[^>]*>(.*?)</div>', rendered, re.S)
    assert match, "the rail rendered no heading"
    heading = match.group(1)
    assert "<span" not in heading and "<svg" not in heading, "a group heading drew something"
    assert "no_such_group_drawing" not in rendered, "the heading's glyph name reached the document"
    assert "Ghost" in rendered, "the entry itself must still render"


def test_every_shipped_entry_draws_its_glyph(console):
    """Every entry the console ships — pinned ones included — names a drawing the sprite carries."""
    app, registrar = console
    rendered = _render(app, dashboard_page.nav_groups(registrar, {"Admin"}, current="/"))
    rail = _rail(rendered)
    for url in PINNED_FOR_ADMIN:
        assert '<use href="#i-' in _anchor(rail, url), f"{url} draws no glyph"
    for urls in GROUPS_FOR_ADMIN.values():
        for url in urls:
            entry = _anchor(rail, url)
            assert '<use href="#i-' in entry, f"{url} draws no glyph"
    symbols = set(re.findall(r'<symbol id="i-([a-z_]+)"', rendered))
    # the fourteen entries' drawings, plus `menu` — the phone-width menu control's glyph, which is
    # chrome in the same sprite and is not a rail entry — plus `foothold`, the Foothold plugin page's
    # entry, and `shield`, the anti-cheat plugin page's entry, whose pages are not registered in this
    # console
    assert len(symbols) == 17, (
        f"the sprite is not the fourteen entry symbols plus `menu`, `foothold` and `shield`: {symbols}")
    assert "menu" in symbols, "the phone-width menu control has no glyph in the sprite"


# --------------------------------------------------------------------- decoration, never a name

def test_every_icon_is_aria_hidden(console):
    """Every glyph — entry and sprite symbol — is decoration; the label is the name."""
    app, registrar = console
    rail = _rail(_render(app, dashboard_page.nav_groups(registrar, {"Admin"}, current="/")))
    svgs = re.findall(r"<svg[^>]*>", rail)
    assert len(svgs) >= len(registrar.nav), \
        f"expected a glyph per entry, found {len(svgs)} svg(s) for {len(registrar.nav)} entries"
    assert [tag for tag in svgs if 'aria-hidden="true"' not in tag] == [], \
        "a glyph is exposed to a screen reader instead of being aria-hidden"


def test_the_active_entry_keeps_its_icon_and_wears_the_accent(console):
    """The row's icon survives the active state and takes the accent with the row."""
    app, registrar = console
    rail = _rail(_render(app, dashboard_page.nav_groups(registrar, {"Admin"}, current="/")))
    active = re.search(r'<a class="on" href="/">(.*?)</a>', rail, re.S)
    assert active, "the rail marks no active entry"
    assert '<span class="ic">' in active.group(1) and "<use" in active.group(1), \
        "the active entry lost its glyph"

    css = SHELL_CSS.read_text(encoding="utf-8")
    accent = re.search(r"\.nav a\.on \.ic \{[^}]*\}", css)
    assert accent, "the active row's icon is not restyled with the row"
    assert "var(--accent)" in accent.group(0), "the active row's icon does not wear the accent"


def test_the_group_heading_has_no_glyph_and_no_icon_column(console):
    """A heading is a bare label: the sheet names no glyph span for it, and the entries keep ONE
    fixed 18px column, so a link label starts on the same x whichever group it is in.

    Two halves, and neither implies the other — the markup emits no glyph span in a heading (pinned
    on a rendered rail below), and the sheet carries no selector that could draw one.
    """
    assert ".grp .g" not in SHEET, \
        "shell.css still carries a selector for a heading's glyph span"

    column, opacity = _rules(".nav a .ic")
    assert column == ("width: 18px; height: 18px; display: grid; place-items: center; "
                      "flex: 0 0 auto;"), column
    assert opacity == "opacity: .9;", opacity


def test_a_group_declares_its_name_and_nothing_else():
    """The heading's declaration is its msgid alone: no glyph field is left for a template to read."""
    assert [field.name for field in fields(NavGroup)] == ["name"]
    assert [group.name for group in NAV_GROUPS] == list(GROUP_ORDER)


# ------------------------------------------- the heading: the rail's gutter, a hairline, no column

def test_the_group_heading_is_a_label_on_the_gutter_closed_by_a_hairline():
    """The heading is a block of its own type on the rail's gutter, closed above by a 1px rule.

    The numbers are the design's; the point is that no declaration of the old row (flex, centred,
    a 10px gap to an icon) survives, because each of those is what made the label read as an entry.
    """
    rule = _rule(".nav .grp")
    assert "display: block" in rule, rule
    assert "display: flex" not in rule, rule
    assert "align-items" not in rule, rule
    assert "gap:" not in rule, rule
    assert "color: var(--text-3)" in rule, rule
    assert "font-size: 10px" in rule, rule
    assert "font-weight: 600" in rule, rule
    assert "text-transform: uppercase" in rule, rule
    assert "letter-spacing: .14em" in rule, rule
    assert "padding: 17px 2px 5px" in rule, rule
    assert "border-top: 1px solid var(--line)" in rule, rule


def test_the_first_heading_is_closed_above_by_the_hairline_the_pinned_entries_end_on(console):
    """The rail now OPENS with the pinned entries, so the first heading is no longer the first child.

    That made the sheet's old ``.nav .grp:first-child`` suppression (the air and the hidden hairline
    for a heading drawn directly under the brand) unreachable, so it was deleted: every heading,
    including the first, is closed above by its own hairline, and THAT is what separates the pinned
    block from the headings. Pinned as the rule's presence on ``.nav .grp`` plus the absence of any
    first-child override, so neither half can move silently.
    """
    assert ".nav .grp:first-child" not in SHEET, \
        "shell.css still carries a first-child heading override; the first heading must keep its hairline"
    assert "border-top: 1px solid var(--line)" in _rule(".nav .grp")

    app, registrar = console
    nav = _nav(_render(app, dashboard_page.nav_groups(registrar, {"Admin"}, current="/")))
    first = re.match(r"\s*(<[^>]+>)", nav)
    assert first, "the nav renders no element at all"
    assert first.group(1).startswith("<a "), \
        f"the rail does not open with a pinned entry: {first.group(1)}"


def test_the_first_group_heading_carries_no_icon_span_and_an_entry_still_does(console):
    """The heading's line is the label alone; the entries below it keep the shared icon column.

    Read off a rail rendered from the REAL ``nav_groups``, so it holds with or without a glyph field
    on the heading: every heading is its label and nothing else, every entry opens on its span.
    """
    app, registrar = console
    rail = _rail(_render(app, dashboard_page.nav_groups(registrar, {"Admin"}, current="/")))

    headings = re.findall(r'<div class="grp"[^>]*>(.*?)</div>', rail, re.S)
    assert headings, "the rail renders no group heading"
    assert headings[0].strip() == "Control", headings[0]
    assert [body for body in headings if "<span" in body or "<svg" in body] == [], \
        "a heading wears an icon span"

    entry = _anchor(rail, "/fleet")
    assert entry.startswith('<span class="ic">'), "the entry lost its icon span"
    assert '<use href="#i-' in entry, "the entry draws no glyph"


def test_the_heading_keeps_the_rails_air_above_the_next_hairline():
    """The last entry of a group keeps the rail's breathing room: 6px between it and the heading."""
    assert "margin-top: 6px" in _rule(".nav a + .grp")


def test_the_rail_is_bounded_and_the_nav_scrolls():
    """The rail cannot grow past the viewport, and its list owns the scroll."""
    assert "min-height: 0" in _rule(".side"), ".side does not shrink to the 100vh grid row"
    assert "overflow: auto" in _rule(".nav"), ".nav is not the rail's scroll box"


def test_the_door_is_pinned_outside_the_scroll_with_the_entry_metrics():
    """The foot door keeps the entry row's row metrics and heading hairline, and cannot shrink."""
    rule = _rule(".side > .door")
    for declaration in ("flex: 0 0 auto", "display: flex", "align-items: center", "gap: 10px",
                        "padding: 17px 10px 8px", "border-top: 1px solid var(--line)"):
        assert declaration in rule, rule
    assert ".nav .door" not in SHEET, "a rule still styles the door inside the scrolling list"
    assert "width: 18px; height: 18px" in _rule(".side > .door .ic")
    assert "width: 15px; height: 15px" in _rule(".side > .door .nav-ic")
    assert "background: var(--panel)" in _rule(".side > .door:hover")
    assert "box-shadow: inset 2px 0 0 var(--accent)" in _rule(".side > .door.on")


def test_the_entry_row_rule_is_unchanged():
    """The links are NOT part of this change: their own rule is compared declaration for declaration.

    Every link label starts on x = 46px today (8px rail padding, 10px row padding, the 18px column,
    the 10px gap), so a heading fix that touched padding or gap would move every label in the rail.
    """
    assert _rule(".nav a") == NAV_LINK_DECLARATIONS


# ------------------------------------------------------------------------------- the chrome words

@pytest.mark.parametrize("language", sorted(GROUP_LABELS_BY_LANGUAGE))
def test_the_group_names_are_translated_in_every_catalog(language):
    """One language per case: the headings read from the compiled ``.mo``, exhaustively pinned."""
    assert LOCALE.is_dir(), f"no locale directory at {LOCALE}"
    translations = gettext.translation("webui", localedir=str(LOCALE), languages=[language],
                                       fallback=True)
    assert tuple(translations.gettext(name) for name in GROUP_ORDER) == \
        GROUP_LABELS_BY_LANGUAGE[language]


def test_a_german_rail_reads_the_german_headings(console):
    """The rail translates the group names at render — the catalog is what the reader sees."""
    app, registrar = console
    rail = dashboard_page.nav_groups(registrar, {"Admin"}, current="/")
    assert _headings(_rail(_render(app, rail, language="de"))) == \
        list(GROUP_LABELS_BY_LANGUAGE["de"])


# --------------------------------------------------- one drawing per entry, section by section

def test_no_two_entries_drawn_in_one_section_share_a_drawing(console, monkeypatch):
    """No two entries drawn beside each other wear the same mark.

    The sections are the rail's own: the pinned entries (one group of their own), then each heading.
    Two identical marks inside one heading read as the same row drawn twice, which is what
    Players/Squadrons in ``Control`` were. The trailing link is drawn at the rail's foot with no
    heading, so it is compared against every entry above it — the Public site page in ``Setup`` and
    the link that leaves the console must not share a drawing either. A site is stubbed in so the
    trailing link is drawn at all (an installation without one renders no link).
    """
    from services.webservice import site_pages

    monkeypatch.setattr(site_pages, "public_site_href", lambda app: "/public")
    _app, registrar = console
    rail = dashboard_page.nav_groups(registrar, {"Admin"}, current="/")
    sections = [("(pinned)", rail["pinned"])]
    sections.extend((group["label"], group["links"]) for group in rail["groups"])

    offenders = []
    for label, links in sections:
        seen: dict[str, str] = {}
        for link in links:
            first = seen.setdefault(link["glyph"], link["url"])
            if first != link["url"]:
                offenders.append(f"{label}: {first} and {link['url']} both wear "
                                 f"{link['glyph']!r}")
    assert offenders == [], f"two entries in one section share a drawing: {offenders}"

    trailing = rail["trailing"]
    if trailing is not None:
        above = {link["glyph"]: link["url"] for _label, links in sections for link in links}
        assert trailing["glyph"] not in above, (
            f"the trailing link ({trailing['url']}) wears {trailing['glyph']!r}, the same drawing "
            f"as {above.get(trailing['glyph'])} above it")
