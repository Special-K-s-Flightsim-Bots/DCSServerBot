"""``/mods manage`` reaches every mod, not the first 25 of each list.

Both selects of the mod manager card painted ``idx < 25`` and stopped there: mod 26 could not be
installed or uninstalled from the card at all. Each select is now drawn a page at a time with the
◀ / ``page n/m`` / ▶ row the shared pick prompt uses, and the option VALUE stays the index in the
FULL ``available`` / ``installed`` list — paging only changes which options are painted, never the
package the callback maps back.

The REAL ``PackageView`` is driven: ``render()`` builds the card, the paging buttons and the selects'
own callbacks are called as Discord calls them. The mod service and the two list helpers are doubles.
"""
from __future__ import annotations

import types

import discord
import pytest

from core import Status
from plugins.modmanager import commands as mod_commands
from plugins.modmanager.commands import PackageView
from services.modmanager import Folder

AVAILABLE = [(Folder.SavedGames, f'Mod{index:02d}', 'v1') for index in range(30)]
INSTALLED = [(Folder.SavedGames, f'Taken{index:02d}', 'v1') for index in range(30)]


# -------------------------------------------------------------------------------------- doubles

class _Response:
    def __init__(self):
        self.defers = 0

    def is_done(self) -> bool:
        return False

    async def defer(self) -> None:
        self.defers += 1

    async def edit_message(self, **kwargs) -> None:
        return None


class _Interaction:
    def __init__(self, *values):
        self.response = _Response()
        self.data = {'values': list(values)}
        self.edited: list[dict] = []

    async def edit_original_response(self, **kwargs) -> None:
        self.edited.append(kwargs)


class _Server:
    def __init__(self, status=Status.SHUTDOWN):
        self.name = 'SRS-1'
        self.status = status


class _Service:
    """The mod service as the card reads it: every call is recorded, nothing touches a disk."""

    log = None

    def __init__(self):
        self.installed: list[tuple] = []
        self.uninstalled: list[tuple] = []

    async def get_latest_version(self, package):
        return None

    async def get_installed_package(self, server, folder, package):
        return None

    async def install_package(self, server, folder, package, version):
        self.installed.append((folder, package, version))
        return True

    async def uninstall_package(self, server, folder, package, version, force=False):
        self.uninstalled.append((folder, package, version))
        return True


class _Plugin:
    def __init__(self, service):
        self.service = service


# ------------------------------------------------------------------------------------- helpers

def _selects(view) -> list[dict]:
    return [component for row in view.to_components() for component in row['components']
            if component.get('type') == 3]


def _values(select: dict) -> list[str]:
    return [option['value'] for option in select['options']]


def _buttons(view, label: str):
    return [item for item in view.children if getattr(item, 'label', None) == label]


def _button(view, label: str, row: int):
    """The button *label* on row *row*: the card pages two selects, each with its own row."""
    for item in view.children:
        if getattr(item, 'label', None) == label and item.row == row:
            return item
    drawn = [(getattr(item, 'label', None) or type(item).__name__, item.row) for item in view.children]
    raise AssertionError(f'no {label!r} button on row {row}; the card draws {drawn}')


class _Card:
    """The card builder: ``await card(installed, available)`` renders it, ``card.lists`` is refreshed."""

    def __init__(self):
        self.lists: dict[str, list[tuple]] = {'installed': [], 'available': []}

    async def __call__(self, installed, available, service=None):
        self.lists['installed'] = list(installed)
        self.lists['available'] = list(available)
        service = service or _Service()
        view = PackageView(_Plugin(service), _Server(), discord.Embed(), list(installed), list(available))
        await view.render()
        return view, service


@pytest.fixture
def card(monkeypatch):
    """Build the mod manager card over *installed* / *available* and render it.

    The two list helpers are patched: the card refreshes both lists after an install, and the
    refreshed values are what ``card.lists`` holds.
    """
    card = _Card()

    async def installed_mods(service, server):
        return list(card.lists['installed'])

    async def available_mods(interaction, service, server):
        return list(card.lists['available'])

    monkeypatch.setattr(mod_commands, 'get_installed_mods', installed_mods)
    monkeypatch.setattr(mod_commands, 'get_available_mods', available_mods)
    return card


# --------------------------------------------------------------------------------------- the pins

@pytest.mark.asyncio
async def test_the_26th_available_mod_is_painted_on_the_second_page(card):
    view, _ = await card([], AVAILABLE)

    assert len(_selects(view)) == 1, 'no mod is installed, so only the install select is drawn'
    assert _values(_selects(view)[0]) == [str(index) for index in range(25)]

    await _button(view, '▶', row=1).callback(_Interaction())

    assert _values(_selects(view)[0]) == [str(index) for index in range(25, 30)], \
        'mod 26..30 are reachable — the idx < 25 cut made them impossible to install'
    assert _button(view, 'page 2/2', row=1)


@pytest.mark.asyncio
async def test_a_mod_picked_on_the_second_page_installs_the_package_that_option_names(card):
    view, service = await card([], AVAILABLE)

    await _button(view, '▶', row=1).callback(_Interaction())
    await view.children[0].callback(_Interaction('27'))

    assert service.installed == [(Folder.SavedGames, 'Mod27', 'v1')], \
        'the option value is the index in the FULL list, so 27 is Mod27 and not the page-local 2'


@pytest.mark.asyncio
async def test_the_26th_installed_mod_is_painted_on_the_second_page_of_the_uninstall_select(card):
    view, _ = await card(INSTALLED, [])

    assert len(_selects(view)) == 1, 'nothing is available, so only the uninstall select is drawn'
    assert _values(_selects(view)[0]) == [str(index) for index in range(25)]

    await _button(view, '▶', row=3).callback(_Interaction())

    assert _values(_selects(view)[0]) == [str(index) for index in range(25, 30)]


@pytest.mark.asyncio
async def test_a_mod_picked_on_the_second_page_uninstalls_the_package_that_option_names(card):
    view, service = await card(INSTALLED, [])

    await _button(view, '▶', row=3).callback(_Interaction())
    await view.children[0].callback(_Interaction('29'))

    assert service.uninstalled == [(Folder.SavedGames, 'Taken29', 'v1')]


@pytest.mark.asyncio
async def test_the_page_index_survives_a_re_render(card):
    """An install re-renders the card; the operator stays on the page they were reading."""
    view, service = await card([], AVAILABLE)

    await _button(view, '▶', row=1).callback(_Interaction())
    card.lists['available'] = [package for package in AVAILABLE if package[1] != 'Mod27']
    await view.children[0].callback(_Interaction('27'))

    assert service.installed, 'the install ran'
    assert _values(_selects(view)[0]) == [str(index) for index in range(25, 29)], \
        'the refresh keeps the page instead of jumping back to page 1'


@pytest.mark.asyncio
async def test_25_mods_still_draw_one_select_and_no_paging_row(card):
    """The control: a list one select can carry draws exactly the card it always drew."""
    view, _ = await card([], AVAILABLE[:25])

    assert len(_selects(view)) == 1
    assert _values(_selects(view)[0]) == [str(index) for index in range(25)]
    assert not _buttons(view, '▶') and not _buttons(view, '◀'), 'no paging row for a list that fits'
