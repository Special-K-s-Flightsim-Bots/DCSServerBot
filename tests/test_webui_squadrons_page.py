"""The console's Squadrons page, rendered through the real application.

The page module owns no statement: every read and write goes through the action seam
(``plugins/userstats/actions.py``), the roster included. These tests register action doubles and
drive the real shell, so the capability gate, the CSRF check, the form parsing and every redirect
run as they do in production.

The surface under test is the list (``/squadrons``) and the ONE add/edit form behind
``/squadrons/new`` and ``/squadrons/<id>/edit``, plus the confirmation the delete control opens.
"""
from __future__ import annotations

import json
import re
import shutil
import types
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from core.action_results import ActionResult
from core import actions as actions_module
from services.webservice import i18n, permissions
from services.webservice.pages import squadrons as squadrons_page
from services.webservice.readmodels import serverconfig as server_config
from test_webui_write_pause import (  # noqa: F401 - fixtures are imported by name
    Cluster, build, clean_registry, client, config_dir, sign_in, token_of,
)

CO = "a" * 32
XO = "b" * 32
THIRD = "c" * 32

IMAGE = "https://cdn.example.test/jolly.png"


class _Stub:
    """The action seam's doubles: one call log and one row list."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.rows: list[dict] = []
        self.roster = list(ROSTER)
        self.roster_fails = False
        self.refuse_members: set[str] = set()

    async def list_squadrons(self, ctx):
        self.calls.append(("list_squadrons", {}))
        return ActionResult(success=True, data={"squadrons": self.rows})

    async def list_squadron_members(self, ctx, **kwargs):
        self.calls.append(("list_squadron_members", kwargs))
        if self.roster_fails:
            return ActionResult(success=False, message="The squadrons could not be read.")
        return ActionResult(success=True, data={"squadron_id": kwargs.get("squadron_id"),
                                                "members": list(self.roster)})

    async def create_squadron(self, ctx, **kwargs):
        self.calls.append(("create_squadron", kwargs))
        return ActionResult(success=True, message="Squadron created.", data={"audit": "recorded"})

    async def update_squadron(self, ctx, **kwargs):
        self.calls.append(("update_squadron", kwargs))
        return ActionResult(success=True, message="Squadron 'Jolly Rogers' saved.",
                            data={"audit": "recorded"})

    async def delete_squadron(self, ctx, **kwargs):
        self.calls.append(("delete_squadron", kwargs))
        return ActionResult(success=True, message="Squadron removed.", data={"audit": "recorded"})

    async def add_squadron_member(self, ctx, **kwargs):
        self.calls.append(("add_squadron_member", kwargs))
        ucid = kwargs.get("ucid")
        if ucid in self.refuse_members:
            return ActionResult(success=False, message=f"No player holds the UCID {ucid}.",
                                data={"audit": "recorded"})
        return ActionResult(success=True, message=f"{ucid} joined 'Jolly Rogers'.",
                            data={"audit": "recorded", "added": True})

    async def remove_squadron_member(self, ctx, **kwargs):
        self.calls.append(("remove_squadron_member", kwargs))
        return ActionResult(success=True, message="Member removed.", data={"audit": "recorded"})

    async def assign_squadron_commander(self, ctx, **kwargs):
        self.calls.append(("assign_squadron_commander", kwargs))
        return ActionResult(success=True, message="Commander set.", data={"audit": "recorded"})

    async def clear_squadron_post(self, ctx, **kwargs):
        self.calls.append(("clear_squadron_post", kwargs))
        return ActionResult(success=True, message=f"The {kwargs.get('rank')} of 'Jolly Rogers' is "
                                                  "empty.", data={"audit": "recorded",
                                                                  "cleared": True})


def _install(stub: _Stub) -> None:
    for name in ("list_squadrons", "list_squadron_members"):
        actions_module._ACTIONS[name] = getattr(stub, name)
        actions_module._ACTION_KINDS[name] = "read"
    for name in ("create_squadron", "update_squadron", "delete_squadron", "add_squadron_member",
                 "remove_squadron_member", "assign_squadron_commander", "clear_squadron_post"):
        actions_module._ACTIONS[name] = getattr(stub, name)
        actions_module._ACTION_KINDS[name] = "write"


def _rows():
    return [
        {"id": 7, "name": "Jolly Rogers", "description": "VF-84", "image_url": IMAGE,
         "locked": False, "co_ucid": CO, "xo_ucid": XO, "role": 123, "channel": 456, "members": 12,
         "first_joined": None, "co_name": "Viper-1", "xo_name": "Maverick"},
        {"id": 8, "name": "Black Aces", "description": "", "image_url": "", "locked": True,
         "co_ucid": "", "xo_ucid": "", "role": None, "channel": None, "members": 0,
         "first_joined": None, "co_name": "", "xo_name": ""},
    ]


ROSTER = ({"ucid": CO, "name": "Viper-1", "rank": "CO"},
          {"ucid": THIRD, "name": "Ghost", "rank": ""},
          {"ucid": XO, "name": "Maverick", "rank": "XO"})


def _role(rid, name, position=0, *, managed=False, default=False):
    """One guild role, duck-typed the way the read model reads it."""
    return types.SimpleNamespace(id=rid, name=name, position=position, managed=managed,
                                 is_default=lambda: default)


def _channel(cid, name, category=None, position=0):
    """One guild channel; a category when *category* is given."""
    return types.SimpleNamespace(
        id=cid, name=name, position=position,
        category=types.SimpleNamespace(name=category) if category else None)


def _guild_bot():
    """A bot double whose one guild holds three usable roles and two channels."""
    guild = types.SimpleNamespace(
        roles=[_role(1, "@everyone", default=True),
               _role(123, "Squadron CO", position=10),
               _role(124, "Squadron XO", position=5),
               _role(125, "Squadron Bot", position=1, managed=True)],
        channels=[_channel(456, "squadron-hq", category="Squadrons"),
                  _channel(457, "squadron-ops", category="Squadrons")])
    return types.SimpleNamespace(guilds=[guild], locals={})


async def _list(http):
    reply = await http.get(squadrons_page.SQUADRONS_PATH)
    assert reply.status_code == 200, reply.text[:400]
    return reply.text


# ------------------------------------------------------------------ the list

@pytest.mark.asyncio
async def test_the_list_renders_the_columns_the_page_names(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _list(http)
    assert "Jolly Rogers" in body and "Black Aces" in body
    # image: a thumbnail when the row carries one, nothing when it does not
    assert f'src="{IMAGE}"' in body
    assert body.count('<img class="av"') == 1, "an empty image_url drew a thumbnail"
    assert "VF-84" in body
    assert "12" in body
    # a command post renders the PLAYER's name, never the bare UCID
    assert "Viper-1" in body and "Maverick" in body
    assert CO in body and XO in body, "the commander's link lost its UCID"
    # one sortable header per column, in the page's own order
    for label in ("Squadron", "Image", "Description", "Members", "CO", "XO", "Locked"):
        assert f">{label} " in body or f">{label}<" in body, f"the header has no {label} column"


@pytest.mark.asyncio
async def test_a_known_commander_is_a_link_to_that_players_page(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _list(http)
    assert f'<a href="/players/{CO}">Viper-1</a>' in body, "the CO is not a link to the player page"
    assert f'<a href="/players/{XO}">Maverick</a>' in body, "the XO is not a link to the player page"


@pytest.mark.asyncio
async def test_a_commander_with_no_player_row_prints_the_ucid_and_no_link(
        config_dir, clean_registry):
    """The commander is a UCID first: an unknown name prints the UCID, never an empty cell."""
    stub = _Stub()
    rows = _rows()
    rows[0]["co_name"] = ""
    stub.rows = rows
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _list(http)
    assert f'<td class="mono">{CO}</td>' in body, "the unknown commander's UCID is not the cell"
    assert f'href="/players/{CO}"' not in body, "an unknown commander was linked anyway"
    assert f'<a href="/players/{XO}">Maverick</a>' in body, "the known XO lost its link"


@pytest.mark.asyncio
async def test_a_squadron_with_no_commander_prints_a_dash_in_both_posts(
        config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _list(http)
    assert body.count('<td class="mono">—</td>') == 2, "an empty command post drew a blank cell"


@pytest.mark.asyncio
async def test_the_list_carries_no_create_form_and_add_posts_to_the_new_page(
        config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _list(http)
    assert 'action="/squadrons/new"' in body, "the Add control does not open the new form page"
    assert 'name="name"' not in body, "the list carries a create form"
    assert 'action="/squadrons/create"' not in body


@pytest.mark.asyncio
async def test_each_row_carries_an_edit_and_a_delete_control(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _list(http)
    forms = re.findall(r'<form method="post" action="([^"]+)">(<input type="hidden" name="_csrf_token" value="[^"]*">)(?:<input[^>]*>)*<button class="act-btn[^"]*" type="submit"[^>]*>', body)
    actions = sorted(action for action, _token, in forms)
    assert actions == ["/squadrons/7/delete", "/squadrons/7/edit",
                       "/squadrons/8/delete", "/squadrons/8/edit"], actions
    assert body.count('type="hidden" name="squadron_id"') == 4


@pytest.mark.asyncio
async def test_a_view_only_caller_sees_no_write_control(config_dir, clean_registry, monkeypatch):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    monkeypatch.setitem(permissions.CAPABILITIES, "squadrons.write", ("Nobody",))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _list(http)
    assert "Jolly Rogers" in body
    assert 'action="/squadrons/new"' not in body
    assert "/squadrons/7/edit" not in body and "/squadrons/7/delete" not in body
    assert '<th scope="col" class="acts">' not in body
    assert '<span class="tag">read-only</span>' in body


@pytest.mark.asyncio
async def test_the_list_reads_through_the_list_action(config_dir, clean_registry):
    stub = _Stub()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        await _list(http)
    assert "list_squadrons" in [name for name, _kwargs in stub.calls]


# ------------------------------------------------------------------ the form

async def _open_form(http, path, token=None):
    """POST one form-page control, as its glyph does, and return the rendered page."""
    if token is None:
        token = token_of(await _list(http))
    reply = await http.post(path, data={"_csrf_token": token})
    assert reply.status_code == 200, reply.text[:400]
    return reply.text


@pytest.mark.asyncio
async def test_the_new_page_renders_the_empty_form(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/new")
    assert 'name="name"' in body and 'value=""' in body
    assert 'action="/squadrons/save"' in body
    assert 'name="image_url"' in body and 'name="role_id"' in body and 'name="channel_id"' in body
    assert 'name="locked"' in body
    assert "Members" not in body, "the new form drew a roster it cannot have"


@pytest.mark.asyncio
async def test_the_edit_page_prefills_and_its_commanders_are_the_roster(
        config_dir, clean_registry):
    """The CO/XO selects offer THIS squadron's members and nothing else, plus an empty option."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/7/edit")
    assert 'action="/squadrons/7/save"' in body
    assert 'value="Jolly Rogers"' in body and ">VF-84</textarea>" in body
    assert f'value="{IMAGE}"' in body
    for field in ("co_ucid", "xo_ucid"):
        select = re.search(rf'<select[^>]*name="{field}">(.*?)</select>', body, re.S)
        assert select, f"the form has no {field} select"
        values = re.findall(r'<option value="([^"]*)"', select.group(1))
        assert values == ["", CO, THIRD, XO], values
        # the option's LABEL is the player's name; the UCID rides in the value only
        assert re.search(rf'<option value="{CO}"[^>]*>Viper-1</option>', select.group(1))
        assert re.search(rf'<option value="{THIRD}"[^>]*>Ghost</option>', select.group(1))
    assert body.count('<option value=""') >= 2, "the commander selects carry no empty option"
    # the roster list itself, with one remove control per member
    assert "Viper-1" in body and "Ghost" in body and "Maverick" in body
    assert body.count("/squadrons/7/members/remove") == 3


@pytest.mark.asyncio
async def test_the_roster_reads_through_the_members_action(config_dir, clean_registry):
    """The page holds no roster statement: the roster arrives from ``list_squadron_members``."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/7/edit")
    roster_calls = [kwargs for name, kwargs in stub.calls
                    if name == squadrons_page.LIST_MEMBERS_ACTION]
    assert roster_calls == [{"squadron_id": 7}], roster_calls
    assert "Viper-1" in body and "Maverick" in body


@pytest.mark.asyncio
async def test_a_failed_roster_read_still_renders_the_form(config_dir, clean_registry):
    """A roster the action cannot answer renders as an empty one — the form still opens."""
    stub = _Stub()
    stub.rows = _rows()
    stub.roster_fails = True
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/7/edit")
    assert 'value="Jolly Rogers"' in body
    assert "No player is on this" in body
    for field in ("co_ucid", "xo_ucid"):
        select = re.search(rf'<select[^>]*name="{field}">(.*?)</select>', body, re.S)
        assert select, f"the form has no {field} select"
        assert re.findall(r'<option value="([^"]*)"', select.group(1)) == [""]


@pytest.mark.asyncio
async def test_the_form_renders_the_search_first_picker(config_dir, clean_registry):
    """The roster control is a search box + a bounded panel + one submit — never a player table."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/7/edit")
    # the single `data-lookup` text field is gone; the picker's own nodes are there
    assert "data-lookup" not in body, "the form still renders the single-field autocomplete"
    assert 'data-player-picker' in body
    assert 'data-picker-query' in body
    assert 'data-picker-results' in body and 'class="pick-list"' in body
    assert 'data-picker-empty' in body
    assert 'data-picker-add' in body
    # the picker asks the console's EXISTING lookup route, the ADD ban dialog's own
    assert 'data-picker-lookup="/actions/ban/players"' in body
    # every roster member's ucid rides the form, so the panel never offers a duplicate
    assert f'data-picker-roster="{CO} {THIRD} {XO}"' in body
    # the roster keeps its rows and gains its own client-side filter
    assert "data-roster-filter" in body
    assert body.count("data-roster-row") == 3
    # the NEW shipped script, and the old one is not loaded on this page
    assert "/static/player-picker.js" in body
    assert "player-lookup.js" not in body


@pytest.mark.asyncio
async def test_the_form_renders_the_guilds_roles_and_channels_as_pickers(
        config_dir, clean_registry, monkeypatch):
    """Both fields are the Configuration tab's picker: a select of the guild's own options."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    monkeypatch.setattr(server_config, "live_bot", lambda: _guild_bot())
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/7/edit")
    for field in ("role_id", "channel_id"):
        assert re.search(rf'<select class="cfg-input" name="{field}">', body), \
            f"{field} is not a picker"
        assert not re.search(rf'<input[^>]*name="{field}"', body), \
            f"{field} still renders a text input"
    # the options are the guild's names, with the id in the value only
    assert '<option value="123" selected>@Squadron CO</option>' in body
    assert '<option value="124">@Squadron XO</option>' in body
    assert '<option value="456" selected>#squadron-hq</option>' in body
    assert '<optgroup label="Squadrons">' in body
    # neither the default role nor a bot role can be a squadron's role
    assert "@everyone" not in body and "@Squadron Bot" not in body
    # the explicit "not set", whose value is the channel sentinel — never a blank
    assert f'<option value="{server_config.CHANNEL_UNSET_VALUE}"' in body
    assert "— not set —" in body


@pytest.mark.asyncio
async def test_with_no_guild_both_pickers_are_disabled_and_say_why(
        config_dir, clean_registry, monkeypatch):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    monkeypatch.setattr(server_config, "live_bot", lambda: None)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/new")
    for field in ("role_id", "channel_id"):
        assert re.search(rf'<select class="cfg-input" name="{field}" disabled>', body), \
            f"{field} is not disabled without a guild"
        assert re.search(rf'<select class="cfg-input" name="{field}" disabled>.*?'
                         rf'<option value="{server_config.CHANNEL_UNSET_VALUE}" selected>',
                         body, re.S), f"{field} offers more than \"not set\" without a guild"
    assert "could not be read right now" in body, "the disabled pickers carry no explanation"


@pytest.mark.asyncio
async def test_a_role_the_guild_does_not_offer_is_its_own_selected_option(
        config_dir, clean_registry, monkeypatch):
    """A deleted role (or one from another guild) must not read as "not set" on an untouched form."""
    stub = _Stub()
    rows = _rows()
    rows[0]["role"] = 999999
    stub.rows = rows
    _install(stub)
    monkeypatch.setattr(server_config, "live_bot", lambda: _guild_bot())
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/7/edit")
    assert '<option value="999999" selected>999999' in body
    assert "not in this guild" in body


@pytest.mark.asyncio
async def test_the_not_set_option_posts_no_id(config_dir, clean_registry):
    """A "not set" picker posts the sentinel; the action receives the empty value it already takes."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/save", data={
            "_csrf_token": token, "name": "VF-1", "description": "",
            "image_url": "", "role_id": server_config.CHANNEL_UNSET_VALUE,
            "channel_id": server_config.CHANNEL_UNSET_VALUE, "locked": "0",
        })
    assert reply.status_code == 303
    written = dict(stub.calls)["create_squadron"]
    assert written["role_id"] == ""
    assert written["channel_id"] == ""


def test_the_role_groups_are_position_ordered_and_skip_everyone_and_bots():
    groups = server_config.guild_role_groups(_guild_bot())
    assert len(groups) == 1 and groups[0].label == "", "roles carry no category group"
    assert [option.label for option in groups[0].options] == ["@Squadron CO", "@Squadron XO"]
    assert [option.value for option in groups[0].options] == ["123", "124"]
    assert server_config.guild_role_groups(None) == ()


@pytest.mark.asyncio
async def test_save_updates_and_returns_to_the_list_with_the_notice(
        config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/save", data={
            "_csrf_token": token, "name": " Jolly Rogers ", "description": "VF-84",
            "image_url": IMAGE, "role_id": "123", "channel_id": "456",
            "co_ucid": CO, "xo_ucid": XO, "locked": "0",
        })
        landed = await _list(http)
    assert reply.status_code == 303
    calls = dict(stub.calls)
    assert calls["update_squadron"]["name"] == "Jolly Rogers"
    assert calls["update_squadron"]["image_url"] == IMAGE
    assert calls["update_squadron"]["locked"] is False
    assert calls["update_squadron"]["squadron_id"] == 7
    # both posts already hold their rank on the roster: no commander write is issued
    assert "assign_squadron_commander" not in calls
    assert "Jolly Rogers&#39; saved." in landed


@pytest.mark.asyncio
async def test_save_refuses_a_commander_the_roster_does_not_hold(
        config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/save", data={
            "_csrf_token": token, "name": "Jolly Rogers", "description": "",
            "image_url": "", "role_id": "", "channel_id": "",
            "co_ucid": "f" * 32, "xo_ucid": "", "locked": "0",
        })
        landed = await _list(http)
    assert reply.status_code == 303
    assert "update_squadron" not in dict(stub.calls), "a refused commander still wrote the squadron"
    assert "assign_squadron_commander" not in dict(stub.calls)
    assert "that player is not on this squadron" in landed


@pytest.mark.asyncio
async def test_save_assigns_a_commander_the_roster_holds(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/save", data={
            "_csrf_token": token, "name": "Jolly Rogers", "description": "",
            "image_url": "", "role_id": "", "channel_id": "",
            "co_ucid": THIRD, "xo_ucid": XO, "locked": "0",
        })
    assert reply.status_code == 303
    calls = dict(stub.calls)
    assert calls["assign_squadron_commander"] == {"squadron_id": 7, "ucid": THIRD, "rank": "CO"}


@pytest.mark.asyncio
async def test_an_emptied_co_select_clears_the_post_the_roster_held(config_dir, clean_registry):
    """"— not set —" on a post the roster holds is a WRITE: the post the pilot held is cleared."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/save", data={
            "_csrf_token": token, "name": "Jolly Rogers", "description": "",
            "image_url": "", "role_id": "", "channel_id": "",
            "co_ucid": "", "xo_ucid": XO, "locked": "0",
        })
        landed = await _list(http)
    assert reply.status_code == 303
    cleared = [kwargs for name, kwargs in stub.calls if name == "clear_squadron_post"]
    assert cleared == [{"squadron_id": 7, "rank": "CO"}], cleared
    assert "assign_squadron_commander" not in dict(stub.calls), \
        "the XO the roster still holds was reassigned"
    assert "The CO of &#39;Jolly Rogers&#39; is empty." in landed, "the clear left no notice"


@pytest.mark.asyncio
async def test_both_emptied_selects_clear_both_posts(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/save", data={
            "_csrf_token": token, "name": "Jolly Rogers", "description": "",
            "image_url": "", "role_id": "", "channel_id": "",
            "co_ucid": "", "xo_ucid": "", "locked": "0",
        })
    assert reply.status_code == 303
    cleared = [kwargs for name, kwargs in stub.calls if name == "clear_squadron_post"]
    assert cleared == [{"squadron_id": 7, "rank": "CO"}, {"squadron_id": 7, "rank": "XO"}], cleared


@pytest.mark.asyncio
async def test_an_emptied_select_on_a_post_nobody_holds_clears_nothing(config_dir, clean_registry):
    """The empty answer is already the state: no write is issued for the post nobody held."""
    stub = _Stub()
    stub.rows = _rows()
    stub.roster = [{"ucid": CO, "name": "Viper-1", "rank": "CO"},
                   {"ucid": XO, "name": "Maverick", "rank": ""}]
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/save", data={
            "_csrf_token": token, "name": "Jolly Rogers", "description": "",
            "image_url": "", "role_id": "", "channel_id": "",
            "co_ucid": "", "xo_ucid": "", "locked": "0",
        })
    assert reply.status_code == 303
    cleared = [kwargs for name, kwargs in stub.calls if name == "clear_squadron_post"]
    assert cleared == [{"squadron_id": 7, "rank": "CO"}], cleared


@pytest.mark.asyncio
async def test_the_new_page_issues_no_clear_for_its_empty_selects(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/save", data={
            "_csrf_token": token, "name": "VF-1", "description": "",
            "image_url": "", "role_id": "", "channel_id": "",
            "co_ucid": "", "xo_ucid": "", "locked": "0",
        })
    assert reply.status_code == 303
    assert "clear_squadron_post" not in dict(stub.calls), "a new squadron cleared a post"


@pytest.mark.asyncio
async def test_the_new_page_saves_through_the_create_action(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/save", data={
            "_csrf_token": token, "name": "  VF-1  ", "description": "Wolves",
            "image_url": "", "role_id": "123", "channel_id": "456", "locked": "1",
        })
    assert reply.status_code == 303
    written = dict(stub.calls)["create_squadron"]
    assert written["name"] == "VF-1"
    assert written["description"] == "Wolves"
    assert written["role_id"] == "123"
    assert written["locked"] is True


@pytest.mark.asyncio
async def test_an_empty_name_is_refused_before_the_action(config_dir, clean_registry):
    stub = _Stub()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/save", data={"_csrf_token": token, "name": "   "})
        landed = await _list(http)
    assert reply.status_code == 303
    assert "create_squadron" not in dict(stub.calls)
    assert squadrons_page.NAME_REQUIRED in landed


# ------------------------------------------------------------------ the members

@pytest.mark.asyncio
async def test_two_ticked_ucids_are_added_one_call_each_and_reported_once(
        config_dir, clean_registry):
    """The picker's ticks are N action calls and ONE notice naming every member it touched."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/members/add", data={
            "_csrf_token": token,
            "ucid": [THIRD.upper(), XO], "member_name": ["Ghost", "Maverick"],
        })
    assert reply.status_code == 200, reply.text[:400]
    calls = [kwargs for name, kwargs in stub.calls if name == "add_squadron_member"]
    assert calls == [{"squadron_id": 7, "ucid": THIRD}, {"squadron_id": 7, "ucid": XO}], calls
    text = reply.text
    assert "Ghost:" in text and "Maverick:" in text, "the one notice does not name both members"
    assert text.count("joined &#39;Jolly Rogers&#39;.") == 2, "the notice lost an outcome"


@pytest.mark.asyncio
async def test_a_refused_tick_is_reported_by_name_beside_the_one_that_worked(
        config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    stub.refuse_members = {"f" * 32}
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/members/add", data={
            "_csrf_token": token,
            "ucid": [THIRD, "f" * 32], "member_name": ["Ghost", "Nobody"],
        })
    assert reply.status_code == 200
    assert [kwargs for name, kwargs in stub.calls if name == "add_squadron_member"] == [
        {"squadron_id": 7, "ucid": THIRD}, {"squadron_id": 7, "ucid": "f" * 32}]
    assert "Ghost:" in reply.text and "Nobody:" in reply.text
    assert "No player holds the UCID" in reply.text, "the refusal's own sentence is missing"


@pytest.mark.asyncio
async def test_a_submit_with_no_tick_writes_nothing(config_dir, clean_registry):
    """The picker posts no ``ucid`` when nothing is ticked, and the route writes nothing."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/members/add",
                                data={"_csrf_token": token, "search": "vip"})
    assert reply.status_code == 200
    assert "add_squadron_member" not in dict(stub.calls), "a tickless submit reached the action"


async def _open_removal(http, ucid, token=None):
    """POST one roster row's remove control, as its glyph does, and return the CONFIRMATION page."""
    if token is None:
        token = token_of(await _list(http))
    reply = await http.post("/squadrons/7/members/remove",
                            data={"_csrf_token": token, "ucid": ucid})
    assert reply.status_code == 200, reply.text[:400]
    return reply.text


def _location(reply) -> str:
    """The path a 303 answers, without the console's mount prefix."""
    assert reply.status_code == 303, reply.text[:400]
    return urlsplit(reply.headers["location"]).path


async def _edit_page(http, squadron_id=7, token=None):
    """Fetch the squadron's own form page, the way its Edit control does, and return the text."""
    return await _open_form(http, f"/squadrons/{squadron_id}/edit", token)


async def _run_removal(http, ucid, *, name=None, token=None):
    """POST the confirmation's own button and return the answer (a 303)."""
    if token is None:
        token = token_of(await _list(http))
    data = {"_csrf_token": token, "ucid": ucid}
    if name is not None:
        data["confirm_name"] = name
    return await http.post("/squadrons/7/members/remove/run", data=data)


@pytest.mark.asyncio
async def test_every_roster_row_opens_the_confirmation_and_none_posts_the_removal(
        config_dir, clean_registry):
    """No removal is reachable from the roster: each row's control OPENS the dialog, never writes."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/7/edit")
    actions = re.findall(r'<form method="post" action="([^"]*members/remove[^"]*)"', body)
    assert actions == ["/squadrons/7/members/remove"] * 3, actions
    assert "/squadrons/7/members/remove/run" not in body, "the roster page posts the removal itself"
    assert "remove_squadron_member" not in dict(stub.calls), "the roster page wrote before asking"


@pytest.mark.asyncio
async def test_the_confirmation_for_a_post_holder_demands_the_players_name(
        config_dir, clean_registry):
    """The CO's row opens the console's dialog with the typed name — as the squadron Delete does."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_removal(http, CO)
    assert 'action="/squadrons/7/members/remove/run"' in body
    assert 'name="confirm_name"' in body, "a post holder's removal asks for no name"
    assert "Viper-1" in body
    assert "holds the CO post" in body, "the dialog does not name the post the removal clears"
    # the dialog carries the target in the body and returns to the squadron's own page once the
    # write answered: the interceptor navigates to `data-back`, never to the route's 303
    assert f'name="ucid" value="{CO}"' in body
    assert 'data-back="/squadrons/7/edit"' in body and "data-await" in body, \
        "the dialog returns the operator to the list instead of the squadron it came from"
    assert "remove_squadron_member" not in dict(stub.calls), "the dialog wrote before it was answered"


@pytest.mark.asyncio
async def test_the_confirmation_for_an_ordinary_member_asks_without_a_name(
        config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_removal(http, THIRD)
    assert 'action="/squadrons/7/members/remove/run"' in body
    assert 'name="confirm_name"' not in body, "an ordinary member's removal demands a name"
    assert "Ghost" in body
    assert "holds the" not in body, "an ordinary member's removal warns about a command post"


@pytest.mark.asyncio
async def test_a_wrong_typed_name_is_refused_and_no_action_runs(config_dir, clean_registry):
    """A mismatch is decided by the ROUTE, before the action: the call log stays EMPTY."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        await _open_removal(http, CO, token)
        stub.calls.clear()                       # the dialog's own reads are behind us
        reply = await _run_removal(http, CO, name="Viper", token=token)
        seam = list(stub.calls)                  # before the page read below records one of its own
        landed = await _edit_page(http, 7, token)
    assert reply.status_code == 303
    assert seam == [], f"a refused removal reached the seam: {seam}"
    assert "Viper-1" in landed, "the member is gone from a refused removal"
    assert "the typed name does not match" in landed


@pytest.mark.asyncio
async def test_the_matching_typed_name_removes_the_member(config_dir, clean_registry):
    """The typed name is compared case-folded with surrounding space stripped."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        await _open_removal(http, CO, token)
        reply = await _run_removal(http, CO, name="  vIpEr-1 ", token=token)
        landed = await _edit_page(http, 7, token)
    assert _location(reply) == "/squadrons/7/edit", \
        "the removal dropped the operator out of the squadron's own page"
    assert dict(stub.calls)["remove_squadron_member"] == {"squadron_id": 7, "ucid": CO}
    assert "Member removed." in landed


@pytest.mark.asyncio
async def test_an_ordinary_members_removal_needs_no_name(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        await _open_removal(http, THIRD, token)
        reply = await _run_removal(http, THIRD, token=token)
        landed = await _edit_page(http, 7, token)
    assert _location(reply) == "/squadrons/7/edit"
    assert dict(stub.calls)["remove_squadron_member"] == {"squadron_id": 7, "ucid": THIRD}
    assert "Member removed." in landed


@pytest.mark.asyncio
async def test_a_removal_that_skipped_its_dialog_is_refused(config_dir, clean_registry):
    """The confirmation is a CONTROL, not a screen: a bare POST to the run route writes nothing."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        stub.calls.clear()
        reply = await _run_removal(http, THIRD, token=token)
        seam = list(stub.calls)                  # before the page read below records one of its own
        landed = await _edit_page(http, 7, token)
    assert reply.status_code == 303
    assert seam == [], f"a dialog-less removal reached the seam: {seam}"
    assert "must be confirmed through its dialog" in landed


@pytest.mark.asyncio
async def test_a_removal_confirmation_is_spent_by_its_first_post(config_dir, clean_registry):
    """A replayed dialog form is refused: one dialog, one removal."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        await _open_removal(http, THIRD, token)
        first = await _run_removal(http, THIRD, token=token)
        replay = await _run_removal(http, THIRD, token=token)
        landed = await _edit_page(http, 7, token)
    assert first.status_code == 303 and replay.status_code == 303
    assert [name for name, _kwargs in stub.calls].count("remove_squadron_member") == 1
    assert "must be confirmed through its dialog" in landed


# --------------------------------------------------- where each roster write lands

@pytest.mark.asyncio
async def test_the_removal_answers_the_squadrons_own_page_with_its_notice(
        config_dir, clean_registry):
    """The removal returns to the page it was posted from, with the notice on that page."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        await _open_removal(http, THIRD, token)
        reply = await _run_removal(http, THIRD, token=token)
        landed = await _edit_page(http, 7, token)
    assert _location(reply) == "/squadrons/7/edit", \
        f"the removal answered {reply.headers.get('location')!r} instead of the squadron's page"
    assert "Member removed." in landed, "the notice is not on the page the removal returned to"
    assert 'action="/squadrons/7/save"' in landed, "the returned page is not the squadron's form"


@pytest.mark.asyncio
async def test_the_add_route_still_answers_the_same_page_it_posts_to(config_dir, clean_registry):
    """Adding a member renders the squadron's form in place — no redirect, same page as before."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/members/add",
                                data={"_csrf_token": token, "ucid": [THIRD],
                                      "member_name": ["Ghost"]})
    assert reply.status_code == 200, reply.text[:400]
    assert "location" not in reply.headers, "the add route started redirecting"
    assert 'action="/squadrons/7/save"' in reply.text, "the add route answered another page"
    assert "Ghost: " in reply.text, "the add route lost its one notice"


@pytest.mark.asyncio
async def test_the_squadron_delete_still_answers_the_list(config_dir, clean_registry):
    """The squadron is gone after the delete, so its own page cannot be the answer: the list is."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/delete/run",
                                data={"_csrf_token": token, "confirm_name": "Jolly Rogers"})
        landed = await _list(http)
    assert _location(reply) == "/squadrons", \
        f"the delete answered {reply.headers.get('location')!r} instead of the list"
    assert "Squadron removed." in landed


# ------------------------------------------------------------------ the delete

@pytest.mark.asyncio
async def test_the_delete_control_opens_the_confirmation_with_the_typed_name(
        config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/delete", data={"_csrf_token": token})
    assert reply.status_code == 200, reply.text[:400]
    body = reply.text
    assert 'action="/squadrons/7/delete/run"' in body
    assert 'name="confirm_name"' in body
    assert "Jolly Rogers" in body
    assert 'data-back="/squadrons"' in body, "the delete no longer returns to the list"
    assert "delete_squadron" not in dict(stub.calls), "the dialog wrote before it was answered"


@pytest.mark.asyncio
async def test_a_wrong_typed_name_is_refused_and_nothing_is_written(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/delete/run",
                                data={"_csrf_token": token, "confirm_name": "Jolly Roger"})
        landed = await _list(http)
    assert reply.status_code == 303
    assert "delete_squadron" not in dict(stub.calls), "a wrong name reached the action"
    assert "Jolly Rogers" in landed, "the squadron is gone from a refused delete"
    assert "the typed name does not match" in landed


@pytest.mark.asyncio
async def test_the_matching_typed_name_deletes_the_squadron(config_dir, clean_registry):
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        token = token_of(await _list(http))
        reply = await http.post("/squadrons/7/delete/run",
                                data={"_csrf_token": token, "confirm_name": "Jolly Rogers"})
        landed = await _list(http)
    assert reply.status_code == 303
    assert dict(stub.calls)["delete_squadron"]["squadron_id"] == 7
    assert "Squadron removed." in landed


# ------------------------------------------------------------------ the declaration

def test_the_capability_and_nav_declaration_is_present():
    capabilities = squadrons_page.capabilities()
    assert capabilities[squadrons_page.SQUADRONS_PATH] == "squadrons.view"
    for path in (squadrons_page.SQUADRONS_NEW_PATH, squadrons_page.SQUADRONS_SAVE_PATH,
                 squadrons_page.SQUADRONS_EDIT_PATH, squadrons_page.SQUADRONS_UPDATE_PATH,
                 squadrons_page.SQUADRONS_DELETE_PATH, squadrons_page.SQUADRONS_DELETE_RUN_PATH,
                 squadrons_page.SQUADRONS_MEMBER_ADD_PATH,
                 squadrons_page.SQUADRONS_MEMBER_REMOVE_PATH,
                 squadrons_page.SQUADRONS_MEMBER_REMOVE_RUN_PATH):
        assert capabilities[path] == "squadrons.write", path
    nav = squadrons_page.nav_items()
    assert len(nav) == 1
    assert nav[0].url == squadrons_page.SQUADRONS_PATH
    assert nav[0].group == "Control"
    assert nav[0].capability == "squadrons.view"


@pytest.mark.asyncio
async def test_the_page_renders_read_only_without_its_actions(config_dir, clean_registry):
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        reply = await http.get(squadrons_page.SQUADRONS_PATH)
    assert reply.status_code == 200
    assert squadrons_page.READ_ONLY in reply.text
    assert 'action="/squadrons/new"' not in reply.text


# ------------------------------------------------------- the shipped picker, against a minimal DOM
#
# WHAT THE SCRIPT DOES IS NOT MARKUP. The panel's rows, the removal of hits already on the roster,
# the pairs a submit posts and the fact that the roster filter asks nothing are all behaviour, so
# none of it can be asserted on a rendered page. This harness loads the REAL shipped file (no copy,
# no re-implementation) into a DOM stub and fires the events a browser would. The stub implements
# only what the file uses: `document.querySelectorAll`, `createElement`, `appendChild`/`removeChild`,
# `textContent`, `hidden`, `checked`, `className`, `setAttribute`/`getAttribute`, `addEventListener`
# and `window.{setTimeout,clearTimeout,fetch}`. `AbortController` is deliberately absent: the guard
# that must hold on its own is the script's own read of what the box currently asks for.

PICKER_JS = Path(squadrons_page.__file__).resolve().parent.parent / "static" / "player-picker.js"

#: the harness's own lookup URL: the console's existing player-search route.
PICKER_LOOKUP = "/actions/ban/players"

PICKER_HARNESS = r"""
/* THE PICKER HARNESS — the shipped /static/player-picker.js driven against a minimal DOM.
 * Usage: node player_picker_harness.js <path to player-picker.js> -> one JSON object on stdout
 */
"use strict";

const fs = require("fs");
const vm = require("vm");

const SOURCE = fs.readFileSync(process.argv[2], "utf8");
const LOOKUP = "/actions/ban/players";
const CO = "a".repeat(32);
const XO = "b".repeat(32);
const MEMBER = "c".repeat(32);
const ONE = {name: "Viper Two", ucid: "d".repeat(32)};
const TWO = {name: "Viper Three", ucid: "e".repeat(32)};

function element(tag) {
  const node = {
    tagName: tag,
    children: [],
    parentNode: null,
    className: "",
    hidden: false,
    value: "",
    checked: false,
    name: "",
    type: "",
    _text: "",
    attributes: {},
    handlers: {},
    setAttribute(name, value) { this.attributes[String(name)] = String(value); },
    getAttribute(name) {
      const key = String(name);
      return Object.prototype.hasOwnProperty.call(this.attributes, key) ? this.attributes[key] : null;
    },
    appendChild(child) { child.parentNode = this; this.children.push(child); return child; },
    removeChild(child) {
      const at = this.children.indexOf(child);
      if (at >= 0) { this.children.splice(at, 1); }
      child.parentNode = null;
      return child;
    },
    addEventListener(kind, fn) { (this.handlers[kind] = this.handlers[kind] || []).push(fn); },
    fire(kind, event) {
      (this.handlers[kind] || []).forEach((fn) => fn(event || {preventDefault() {}}));
    },
    querySelector(selector) {
      const attr = attrOf(selector);
      const hits = descendants(this).filter((node) => hasAttr(node, attr));
      return hits.length ? hits[0] : null;
    },
    querySelectorAll(selector) {
      const attr = attrOf(selector);
      return descendants(this).filter((node) => hasAttr(node, attr));
    },
  };
  Object.defineProperty(node, "textContent", {
    get() {
      if (this._text) { return this._text; }
      return this.children.map((child) => child.textContent).join("");
    },
    set(value) {
      this._text = value === null || value === undefined ? "" : String(value);
      this.children = [];
    },
  });
  return node;
}

function descendants(node) {
  const found = [];
  node.children.forEach((child) => { found.push(child); found.push(...descendants(child)); });
  return found;
}

function attrOf(selector) {
  const match = /^\[([^\]]+)\]$/.exec(selector);
  return match ? match[1] : selector;
}

function hasAttr(node, name) {
  return Object.prototype.hasOwnProperty.call(node.attributes, name);
}

let timers = [];
let fetches = [];
let answers = [];

const windowStub = {
  setTimeout(fn) { const entry = {fn, cancelled: false}; timers.push(entry); return entry; },
  clearTimeout(entry) {
    if (!entry) { return; }
    entry.cancelled = true;
    const at = timers.indexOf(entry);
    if (at >= 0) { timers.splice(at, 1); }
  },
  fetch(url) {
    fetches.push(url);
    return new Promise((resolve, reject) => { answers.push({resolve, reject}); });
  },
};

function runTimers() {
  timers.splice(0).forEach((entry) => { if (!entry.cancelled) { entry.fn(); } });
}

function answer(payload, ok) {
  const hit = answers.shift();
  hit.resolve({ok: ok === undefined ? true : ok, json: () => Promise.resolve(payload)});
}

function fail() {
  answers.shift().reject(new Error("offline"));
}

async function flush() {
  for (let index = 0; index < 12; index += 1) { await Promise.resolve(); }
}

function mount() {
  timers = [];
  fetches = [];
  answers = [];

  const form = element("form");
  form.setAttribute("data-picker-form", "");
  form.setAttribute("data-picker-lookup", LOOKUP);
  form.setAttribute("data-picker-roster", [CO, XO, MEMBER].join(" "));

  const query = element("input");
  query.setAttribute("data-picker-query", "");
  form.appendChild(query);

  const results = element("div");
  results.setAttribute("data-picker-results", "");
  results.className = "pick-list";
  const empty = element("p");
  empty.setAttribute("data-picker-empty", "");
  empty.textContent = "No player matches this search.";
  empty.hidden = true;
  results.appendChild(empty);
  form.appendChild(results);

  const add = element("button");
  add.setAttribute("data-picker-add", "");
  form.appendChild(add);

  const panel = element("div");
  panel.setAttribute("data-player-picker", "");
  panel.appendChild(form);

  const filter = element("input");
  filter.setAttribute("data-roster-filter", "");
  panel.appendChild(filter);

  const rows = [["Viper-1", CO, "CO"], ["Ghost", MEMBER, ""], ["Maverick", XO, "XO"]]
    .map(([name, ucid, rank]) => {
      const row = element("div");
      row.setAttribute("data-roster-row", "");
      row.textContent = [name, ucid, rank].join(" ");
      panel.appendChild(row);
      return row;
    });

  const body = element("body");
  body.appendChild(panel);

  const documentStub = {
    readyState: "complete",
    createElement: element,
    querySelectorAll: (selector) => body.querySelectorAll(selector),
    addEventListener() {},
  };
  vm.runInContext(SOURCE, vm.createContext({
    window: windowStub, document: documentStub, encodeURIComponent, console,
  }));
  return {form, query, results, empty, filter, rows};
}

function snapshot(ui) {
  const boxes = ui.results.querySelectorAll("[data-picker-ucid]");
  return {
    rows: boxes.map((box) => ({
      name: box.getAttribute("data-picker-name"),
      ucid: box.getAttribute("data-picker-ucid"),
      label: box.parentNode.children[1].textContent,
      key: box.parentNode.children[2].textContent,
      keyClass: box.parentNode.children[2].className,
    })),
    empty: ui.empty.hidden === false,
    emptyText: ui.empty.textContent,
    fetches: fetches.slice(),
  };
}

function hidden(ui) {
  return ui.form.children
    .filter((node) => node.type === "hidden")
    .map((node) => [node.name, node.value]);
}

async function main() {
  const states = {};

  /* 1. nothing typed: no request, no rows, the panel silent. */
  let ui = mount();
  states.initial = {...snapshot(ui), timers: timers.length};

  /* 2. a typed burst asks ONCE, and only after the burst ends. */
  ui.query.value = "vip";
  ui.query.fire("input");
  states.typed = {fetches: fetches.slice(), timers: timers.length};
  runTimers();
  states.asked = snapshot(ui);

  /* 3. a hit already on the roster is NOT offered; the rest are, checkbox + name + mono ucid. */
  answer({players: [ONE, {name: "Ghost", ucid: MEMBER}, TWO]});
  await flush();
  states.offered = snapshot(ui);

  /* 4. two ticks post two (ucid, member_name) pairs, in tick order. */
  const boxes = ui.results.querySelectorAll("[data-picker-ucid]");
  boxes[0].checked = true;
  boxes[1].checked = true;
  let prevented = false;
  ui.form.fire("submit", {preventDefault() { prevented = true; }});
  states.submitted = {prevented, pairs: hidden(ui)};

  /* 5. nothing ticked posts nothing. */
  ui = mount();
  ui.query.value = "vip";
  ui.query.fire("input");
  runTimers();
  answer({players: [ONE]});
  await flush();
  prevented = false;
  ui.form.fire("submit", {preventDefault() { prevented = true; }});
  states.no_tick = {prevented, pairs: hidden(ui)};

  /* 6. nobody matched (an empty answer) and a refused one: the panel says so, never an error. */
  ui = mount();
  ui.query.value = "nobody";
  ui.query.fire("input");
  runTimers();
  answer({players: []});
  await flush();
  states.no_match = snapshot(ui);

  ui = mount();
  ui.query.value = "refused";
  ui.query.fire("input");
  runTimers();
  answer(null, false);
  await flush();
  states.refused = snapshot(ui);

  ui = mount();
  ui.query.value = "offline";
  ui.query.fire("input");
  runTimers();
  fail();
  await flush();
  states.offline = snapshot(ui);

  /* 7. a stale answer is dropped; the answer to the box's current query paints. */
  ui = mount();
  ui.query.value = "vip";
  ui.query.fire("input");
  runTimers();
  ui.query.value = "via";
  ui.query.fire("input");
  runTimers();
  answer({players: [ONE]});
  await flush();
  states.stale_ignored = snapshot(ui);
  answer({players: [TWO]});
  await flush();
  states.answer_taken = snapshot(ui);

  /* 8. the roster filter hides rows by their own text, and asks NOTHING. */
  ui = mount();
  ui.filter.value = "gh";
  ui.filter.fire("input");
  states.filtered = {hiddenRows: ui.rows.map((row) => row.hidden), fetches: fetches.slice()};
  ui.filter.value = "";
  ui.filter.fire("input");
  states.unfiltered = ui.rows.map((row) => row.hidden);

  process.stdout.write(JSON.stringify({states}));
}

main().catch((error) => { process.stderr.write(String(error && error.stack)); process.exit(1); });
"""

requires_node = pytest.mark.skipif(shutil.which("node") is None,
                                   reason="node is not installed: the shipped script cannot be run")


@pytest.fixture(scope="module")
def picker_states(tmp_path_factory):
    """The shipped picker's own answers, booted against a minimal DOM by the harness."""
    from conftest import run_node_harness

    harness = tmp_path_factory.mktemp("picker") / "player_picker_harness.js"
    harness.write_text(PICKER_HARNESS, encoding="utf-8")
    assert PICKER_JS.is_file(), "the shipped picker script is missing"
    done = run_node_harness(["node", str(harness), str(PICKER_JS)])
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["states"]


@requires_node
def test_nothing_is_asked_until_the_search_box_is_typed_in(picker_states):
    assert picker_states["initial"]["rows"] == []
    assert picker_states["initial"]["fetches"] == []
    assert picker_states["initial"]["empty"] is False, "the panel spoke before a search"


@requires_node
def test_a_typed_burst_asks_the_consoles_lookup_route_once(picker_states):
    assert picker_states["typed"]["fetches"] == [], "a request went out before the burst ended"
    assert picker_states["typed"]["timers"] == 1, "the burst was not debounced"
    assert picker_states["asked"]["fetches"] == [f"{PICKER_LOOKUP}?q=vip"], \
        "one typed burst did not resolve to exactly one request"


@requires_node
def test_a_hit_already_on_the_roster_is_not_offered(picker_states):
    """The lookup answers with one roster member; it is left out, the others are drawn as ticks."""
    offered = picker_states["offered"]
    assert [row["ucid"] for row in offered["rows"]] == ["d" * 32, "e" * 32], offered["rows"]
    assert THIRD not in [row["ucid"] for row in offered["rows"]], \
        "the panel offered a player already on the roster"
    assert [row["label"] for row in offered["rows"]] == ["Viper Two", "Viper Three"]
    assert all(row["keyClass"] == "mono" for row in offered["rows"]), "the UCID is not in mono"
    assert offered["empty"] is False and offered["rows"]


@requires_node
def test_two_ticks_post_one_pair_each_and_no_tick_posts_nothing(picker_states):
    submitted = picker_states["submitted"]
    assert submitted["prevented"] is False, "the form refused a submit that had ticks"
    assert submitted["pairs"] == [
        ["ucid", "d" * 32], ["member_name", "Viper Two"],
        ["ucid", "e" * 32], ["member_name", "Viper Three"],
    ], submitted["pairs"]
    no_tick = picker_states["no_tick"]
    assert no_tick["prevented"] is True, "a submit with nothing ticked still posted"
    assert no_tick["pairs"] == [], "a submit with nothing ticked carried fields"


@requires_node
def test_an_empty_refused_or_failed_search_leaves_the_panel_wording_only(picker_states):
    for state in ("no_match", "refused", "offline"):
        answer = picker_states[state]
        assert answer["rows"] == [], f"{state}: an offer was drawn"
        assert answer["empty"] is True, f"{state}: the panel said nothing"
        assert answer["emptyText"] == "No player matches this search.", state


@requires_node
def test_a_stale_answer_is_ignored(picker_states):
    assert picker_states["stale_ignored"]["rows"] == [], \
        "the answer to the abandoned query was painted"
    taken = picker_states["answer_taken"]
    assert [row["label"] for row in taken["rows"]] == ["Viper Three"], \
        "the answer that belongs to the box's current query was lost"


@requires_node
def test_the_roster_filter_hides_rows_and_asks_nothing(picker_states):
    filtered = picker_states["filtered"]
    assert filtered["hiddenRows"] == [True, False, True], filtered["hiddenRows"]
    assert filtered["fetches"] == [], "the roster filter queried something"
    assert picker_states["unfiltered"] == [False, False, False]


# ------------------------------------------------------------------------ the stylesheet's class

def test_the_bounded_list_is_one_reusable_class_and_no_squadron_rule():
    """The scrollable panel is a GENERAL component: one class, its height and its scrollbar."""
    sheet = (Path(squadrons_page.__file__).resolve().parent.parent / "static" / "shell.css")
    text = sheet.read_text(encoding="utf-8")
    assert ".sq-" not in text, "the sheet carries a squadron-specific class"
    rules = re.findall(r"\.pick-list\s*\{([^}]*)\}", text)
    assert len(rules) == 1, f"the sheet declares .pick-list {len(rules)} times"
    assert "max-height" in rules[0] and "overflow-y: auto" in rules[0], rules[0]


# ----------------------------------------------------------- the language switch's return path

def _language_request(path: str, page_paths: tuple[str, ...]):
    """A request whose app carries a registrar declaring ``page_paths``."""
    registrar = types.SimpleNamespace(page_paths=page_paths)
    app = types.SimpleNamespace(state=types.SimpleNamespace(webui_registrar=registrar))
    return types.SimpleNamespace(app=app, url=types.SimpleNamespace(path=path))


def test_a_language_switch_on_a_form_page_returns_to_the_declared_page():
    """The defect: a sub-page fell back to the site root. It must land on its declaring page."""
    assert i18n._return_path(_language_request("/squadrons/7/edit", ("/squadrons",))) == "/squadrons"
    assert i18n._return_path(_language_request("/squadrons", ("/squadrons",))) == "/squadrons"
    assert i18n._return_path(
        _language_request("/players/" + "f" * 32, ("/players",))) == "/players"
    assert i18n._return_path(_language_request("/nope/x", ("/squadrons", "/players"))) == "/"


def test_the_longest_declared_prefix_wins():
    """A declared sub-page owns its own sub-routes rather than the shorter page above it."""
    page_paths = ("/squadrons", "/squadrons/7")
    assert i18n._return_path(_language_request("/squadrons/7/edit", page_paths)) == "/squadrons/7"


def test_a_prefix_only_matches_on_a_segment_boundary():
    """``/squadronsx`` is not under ``/squadrons``; a bare string prefix would wrongly match it."""
    assert i18n._return_path(_language_request("/squadronsx", ("/squadrons",))) == "/"


def test_the_sign_in_page_returns_to_itself():
    from services.webservice.auth import routes as auth_routes
    assert i18n._return_path(
        _language_request(auth_routes.LOGIN_PATH, ())) == auth_routes.LOGIN_PATH


@pytest.mark.asyncio
async def test_the_form_pages_language_switch_returns_to_the_squadron_list(
        config_dir, clean_registry):
    """The live defect: the control on ``/squadrons/7/edit`` pointed at ``/`` — the public site."""
    stub = _Stub()
    stub.rows = _rows()
    _install(stub)
    app = build(config_dir, Cluster([]))
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = await _open_form(http, "/squadrons/7/edit")
    assert "next=/squadrons" in body, \
        "the form's language switch does not return to the declared /squadrons page"

