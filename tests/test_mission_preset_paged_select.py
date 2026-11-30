"""``/mission fog_animation`` offers every manual fog preset, not the first 25.

The command built the pick's options itself and then passed ``options[:25]`` to the view, logging a
warning when a node carried more manual fog presets than one select can hold: preset 26 and everything
after it could not be applied. The options are now built by ``fog_preset_options`` and the view pages
them itself, in the ◀ / ``page n/m`` / ▶ shape the shared pick prompt uses.

A single-value pick answers ONE preset, so a tick on another page replaces the one before it. The REAL
``PresetView`` callbacks are driven with doubles; no live Discord.
"""
from __future__ import annotations

import pytest

from discord import SelectOption

from plugins.mission.views import PresetView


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
    def __init__(self):
        self.response = _Response()


# ------------------------------------------------------------------------------------- helpers

def _options(count: int) -> list[SelectOption]:
    return [SelectOption(label=f'fog-{index:02d}') for index in range(count)]


def _selects(view) -> list[dict]:
    return [component for row in view.to_components() for component in row['components']
            if component.get('type') == 3]


def _values(view) -> list[str]:
    return [option['value'] for option in _selects(view)[0]['options']]


def _button(view, label: str):
    for item in view.children:
        if getattr(item, 'label', None) == label:
            return item
    labels = [getattr(item, 'label', None) or type(item).__name__ for item in view.children]
    raise AssertionError(f'no {label!r} button on the view; it draws {labels}')


async def _press(item) -> _Interaction:
    interaction = _Interaction()
    await item.callback(interaction)
    return interaction


async def _tick(view, value: str) -> None:
    view.picks._values = [value]
    await view.picks.callback(_Interaction())


def _manual_fog(count: int) -> dict:
    """*count* presets of the shape the command keeps: a ``fog`` block with ``mode: manual``."""
    return {f'fog-{index:02d}': {'fog': {'mode': 'manual', 1: {'visibility': 100, 'thickness': 0}}}
            for index in range(count)}


# --------------------------------------------------------------------------------------- the pins

@pytest.mark.asyncio
async def test_the_preset_after_the_first_25_is_painted_on_the_second_page():
    view = PresetView(_options(30), multi=False)

    assert len(_selects(view)) == 1
    assert _values(view) == [f'fog-{index:02d}' for index in range(25)]

    await _press(view.next_page)

    assert _values(view) == [f'fog-{index:02d}' for index in range(25, 30)], \
        'preset 26..30 are reachable — the slice made them impossible to apply'


@pytest.mark.asyncio
async def test_a_single_preset_pick_answers_one_value_across_the_pages():
    view = PresetView(_options(30), multi=False)

    await _tick(view, 'fog-03')
    await _press(view.next_page)
    await _tick(view, 'fog-29')
    assert view.chosen() == ['fog-29'], 'a single pick reports ONE preset: the last tick'

    await _press(view.confirm)

    assert view.result == ['fog-29']


@pytest.mark.asyncio
async def test_25_presets_still_draw_one_select_and_no_paging_row():
    """The control: a node with 25 manual fog presets sees the plain pick it always saw."""
    view = PresetView(_options(25), multi=False)

    assert len(_selects(view)) == 1
    assert len(_values(view)) == 25
    assert not [item for item in view.children if getattr(item, 'label', None) in ('◀', '▶')]


def test_every_manual_fog_preset_of_the_file_is_offered():
    """The command's own option building keeps all 30 manual presets, hidden ones excluded."""
    from plugins.mission.commands import fog_preset_options

    presets = _manual_fog(30)
    presets['hidden-one'] = {'hidden': True, 'fog': {'mode': 'manual'}}
    presets['other-mode'] = {'fog': {'mode': 'auto'}}

    options = fog_preset_options(presets)

    assert len(options) == 30, 'no preset is dropped: the view pages them'
    assert [option.label for option in options] == [f'fog-{index:02d}' for index in range(30)]
