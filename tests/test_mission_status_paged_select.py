"""The mission switch of ``/mission server status`` reaches EVERY mission, not only the first 25.

One Discord select carries 25 options, and the status view used to slice the mission list to that
length, so mission 26 and everything after it could not be loaded from the view at all. The select is
now drawn a page at a time, with the ◀ / ``page n/m`` / ▶ row the shared pick prompt uses, and the
option VALUE stays the mission's index in the FULL list, so a page only changes which missions are
painted.

The REAL ``ServerView`` is driven: ``render()`` builds the message, the paging button and the
select's own callback are called exactly as Discord calls them. Only ``Report`` (the embed renderer)
and the server are doubles: no live Discord, no DCS.
"""
from __future__ import annotations

import types

import discord
import pytest

from core import Status
from plugins.mission import views as mission_views
from plugins.mission.views import ServerView

MISSIONS = [f"/missions/mission-{index:02d}.miz" for index in range(1, 31)]


# -------------------------------------------------------------------------------------- doubles

class _Response:
    def __init__(self):
        self.defers = 0
        self.edits: list[dict] = []

    def is_done(self) -> bool:
        return False

    async def defer(self) -> None:
        self.defers += 1

    async def edit_message(self, **kwargs) -> None:
        self.edits.append(kwargs)


class _Interaction:
    """The slice of ``discord.Interaction`` the view touches, with the select's values in ``data``."""

    def __init__(self, *values):
        self.response = _Response()
        self.client = types.SimpleNamespace()
        self.data = {'values': list(values)}
        self.edited: list[dict] = []

    async def edit_original_response(self, **kwargs) -> None:
        self.edited.append(kwargs)

    async def original_response(self):
        return types.SimpleNamespace(embeds=[discord.Embed()])


class _Server:
    def __init__(self, missions, status=Status.STOPPED):
        self.name = 'SRS-1'
        self.status = status
        self.missions = missions
        self.loaded: list[int] = []

    async def getMissionList(self):
        return list(self.missions)

    async def loadMission(self, index: int, modify_mission: bool = True) -> bool:
        self.loaded.append(index)
        return True

    async def wait_for_status_change(self, states, timeout):
        return None


class _Report:
    """``Report`` as the view reads it: constructed, then rendered into an embed holder."""

    def __init__(self, *args, **kwargs):
        pass

    async def render(self, **kwargs):
        return types.SimpleNamespace(embed=discord.Embed(title='status'))


# ------------------------------------------------------------------------------------- helpers

def _selects(view) -> list[dict]:
    """The select components of the message the view paints, exactly as Discord receives them."""
    return [component for row in view.to_components() for component in row['components']
            if component.get('type') == 3]


def _button(view, label: str):
    for item in view.children:
        if getattr(item, 'label', None) == label:
            return item
    labels = [getattr(item, 'label', None) or type(item).__name__ for item in view.children]
    raise AssertionError(f'no {label!r} button on the view; it draws {labels}')


def _control(view, emoji: str):
    """The card's own control buttons carry an emoji, not a label."""
    for item in view.children:
        if str(getattr(item, 'emoji', '')) == emoji:
            return item
    drawn = [str(getattr(item, 'emoji', None) or getattr(item, 'label', None)) for item in view.children]
    raise AssertionError(f'no {emoji!r} button on the view; it draws {drawn}')


def _values(view) -> list[str]:
    return [option['value'] for option in _selects(view)[0]['options']]


@pytest.fixture
def rendered(monkeypatch):
    """Build the status view over *missions* and render it, the way the command does."""
    monkeypatch.setattr(mission_views, 'Report', _Report)

    async def build(missions, status=Status.STOPPED):
        server = _Server(missions, status)
        view = ServerView(server)
        await view.render(_Interaction())
        return view, server

    return build


# --------------------------------------------------------------------------------------- the pins

@pytest.mark.asyncio
async def test_the_mission_after_the_first_25_is_painted_on_the_second_page(rendered):
    view, _ = await rendered(MISSIONS)

    assert len(_selects(view)) == 1, 'the missions are one select, paged'
    assert _values(view) == [str(index) for index in range(25)], \
        'page 1 holds the first 25 missions, its last value being the index 24'

    await _button(view, '▶').callback(_Interaction())

    assert _values(view) == [str(index) for index in range(25, 30)], \
        'page 2 holds missions 26..30 — the ones the slice made unreachable'
    assert _button(view, 'page 2/2'), 'the status button states the page'


@pytest.mark.asyncio
async def test_the_26th_mission_loads_by_its_index_in_the_full_list(rendered):
    view, server = await rendered(MISSIONS)

    await _button(view, '▶').callback(_Interaction())
    await view.children[0].callback(_Interaction('29'))

    assert server.loaded == [30], \
        'the option value is the index in the FULL list, so 29 loads the 30th mission'


@pytest.mark.asyncio
async def test_the_page_index_survives_a_re_render(rendered):
    view, _ = await rendered(MISSIONS)
    await _button(view, '▶').callback(_Interaction())

    # any other control re-renders the view (pause/stop/toggle all do): the page is kept
    await _control(view, '⛅').callback(_Interaction())

    assert _values(view) == [str(index) for index in range(25, 30)], \
        'a re-render keeps the page the operator was on'


@pytest.mark.asyncio
async def test_25_missions_still_draw_one_select_and_no_paging_row(rendered):
    """The control: nothing changes for a list one select can carry."""
    view, _ = await rendered(MISSIONS[:25])

    assert len(_selects(view)) == 1
    assert _values(view) == [str(index) for index in range(25)]
    assert not [item for item in view.children if getattr(item, 'label', None) in ('◀', '▶')], \
        'no paging row for a list that fits'
