"""``selection()`` pages a list longer than one Discord select.

A select carries 25 options at most, so the shared pick prompt used to be unsendable the moment a
prompt crossed that line — 26+ servers in a cluster, a long mission or mod list. ``selection()`` now
splits such a list into pages of :data:`SELECT_LIMIT` and hands them to ``PagedSelectView``, whose
paging the sibling pin file already covers; these tests grade the CHOICE and the shape of the answer
(str for a single pick, the list for a multi one, ``None`` for no pick).

No live Discord is involved: the context double records the view and answers it the way a member
would, through the same callbacks the buttons and the select call.
"""
from __future__ import annotations

from typing import cast

import pytest
from discord import SelectOption
from discord.ext import commands

from core.utils.discord import PagedSelectView, SELECT_LIMIT, SelectView, select_pages, selection


# -------------------------------------------------------------------------------------- doubles

class _Response:
    def __init__(self):
        self.defers = 0

    def is_done(self) -> bool:
        return False

    async def defer(self):
        self.defers += 1

    async def edit_message(self, **kwargs):
        return None


class _Interaction:
    def __init__(self):
        self.response = _Response()


class _Message:
    def __init__(self):
        self.deleted = False

    async def delete(self):
        self.deleted = True


class _Context:
    """A ``commands.Context`` as ``selection()`` reads it: ``send()`` returns the message to delete."""

    def __init__(self, answer):
        self._answer = answer
        self.view = None
        self.message = _Message()

    async def send(self, **kwargs):
        self.view = kwargs['view']
        await self._answer(self.view)
        return self.message


def _options(values) -> list[SelectOption]:
    return [SelectOption(label=str(value), value=str(value)) for value in values]


async def _press(item) -> None:
    await item.callback(_Interaction())


async def _tick(view, value: str) -> None:
    """Tick *value* on whichever page of *view* carries it, as the select callback does."""
    while value not in [option.value for option in view._pages[view._page]]:
        await _press(view.next_page)
    view.picks._values = [value]
    await view.picks.callback(_Interaction())


def _select(view) -> dict:
    return view.to_components()[0]['components'][0]


# ------------------------------------------------------------------------------------ the pages

def test_a_long_list_is_split_in_order_and_a_short_one_is_not_split_at_all():
    options = _options([f'S{i}' for i in range(40)])

    pages = select_pages(options)

    assert [len(page) for page in pages] == [SELECT_LIMIT, 15]
    assert [option.value for page in pages for option in page] == [option.value for option in options]
    assert select_pages(options[:SELECT_LIMIT]) == [options[:SELECT_LIMIT]]
    assert select_pages([], size=10) == []


# ------------------------------------------------------------------------------- the choke point

@pytest.mark.asyncio
async def test_a_list_past_the_limit_is_drawn_paged_and_a_single_pick_answers_a_str():
    options = _options([f'Server-{i:02d}' for i in range(1, 41)])

    async def answer(view):
        await _tick(view, 'Server-40')
        await _press(view.confirm)

    prompt = _Context(answer)
    picked = await selection(cast(commands.Context, prompt),
                             title='To which server do you want to upload?', options=options)

    assert isinstance(prompt.view, PagedSelectView), 'a select cannot carry 40 options, so it must page'
    assert [len(page) for page in prompt.view._pages] == [25, 15]
    assert picked == 'Server-40', 'a single pick answers the value, not a list'
    assert prompt.message.deleted, 'the prompt is removed once it has been answered'


@pytest.mark.asyncio
async def test_every_page_discord_receives_carries_at_most_25_options_and_a_bound_within_them():
    options = _options([f'Server-{i:02d}' for i in range(1, 41)])
    seen: list[dict] = []

    async def answer(view):
        for _ in range(len(view._pages)):
            seen.append(dict(_select(view)))
            await _press(view.next_page)
        await _press(view.confirm)

    await selection(cast(commands.Context, _Context(answer)), options=options, max_values=len(options))

    assert len(seen) == 2
    for select in seen:
        assert len(select['options']) <= 25
        assert select['max_values'] <= len(select['options']), \
            'Discord refuses a bound above the page count ("Must be N or more in length")'


@pytest.mark.asyncio
async def test_a_multi_pick_answers_every_tick_in_list_order_across_the_pages():
    options = _options([f'Mod-{i:02d}' for i in range(1, 31)])

    async def answer(view):
        await _tick(view, 'Mod-02')
        await _press(view.next_page)
        await _tick(view, 'Mod-30')
        await _press(view.confirm)

    picked = await selection(cast(commands.Context, _Context(answer)), options=options,
                             max_values=len(options))

    assert picked == ['Mod-02', 'Mod-30'], 'page order, then the option order inside a page'


@pytest.mark.asyncio
async def test_a_list_the_select_can_carry_is_still_drawn_as_one_select():
    """The control: nothing changes for a prompt that fits, so the paging row cannot creep in."""
    options = _options([f'S{i}' for i in range(SELECT_LIMIT)])

    async def answer(view):
        view.result = 'S3'
        view.stop()

    prompt = _Context(answer)
    picked = await selection(cast(commands.Context, prompt), options=options)

    assert isinstance(prompt.view, SelectView) and not isinstance(prompt.view, PagedSelectView)
    assert picked == 'S3'


@pytest.mark.asyncio
async def test_a_pick_nobody_confirms_answers_none():
    async def answer(view):
        await _press(view.cancel)

    assert await selection(cast(commands.Context, _Context(answer)),
                           options=_options([f'S{i}' for i in range(30)])) is None


@pytest.mark.asyncio
async def test_one_option_answers_its_value_and_sends_nothing_and_no_option_answers_none():
    prompt = _Context(lambda view: None)
    as_context = cast(commands.Context, prompt)
    assert await selection(as_context, options=_options(['only'])) == 'only'
    assert prompt.view is None, 'a single option needs no prompt'

    assert await selection(as_context, options=[]) is None
    assert prompt.view is None


@pytest.mark.asyncio
async def test_a_single_value_pick_takes_the_last_tick_not_two_answers_from_two_pages():
    """A pick may report ONE value, so a later tick replaces the option ticked on the page before."""
    options = _options([f'S{i}' for i in range(31)])

    async def answer(view):
        await _tick(view, 'S3')
        await _press(view.next_page)
        await _tick(view, 'S30')
        assert view.chosen() == ['S30'], 'the earlier page does not still count'
        await _press(view.confirm)

    picked = await selection(cast(commands.Context, _Context(answer)), options=options)

    assert picked == 'S30'


@pytest.mark.asyncio
async def test_a_preticked_option_is_what_ok_answers_without_any_click():
    """``server_selection`` marks the channel's own server as the default tick."""
    options = [SelectOption(label='A', value='a')] + \
              [SelectOption(label=f'B{i}', value=f'b{i}') for i in range(30)] + \
              [SelectOption(label='C', value='c', default=True)]
    pages = select_pages(options)
    view = PagedSelectView(pages=pages)

    await _press(view.confirm)

    assert view.chosen() == ['c'], 'the option the caller pre-ticked survives the page paint'
