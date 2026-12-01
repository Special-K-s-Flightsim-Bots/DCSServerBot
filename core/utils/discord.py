from __future__ import annotations

import asyncio
import discord
import functools
import logging
import os
import re

from contextlib import suppress
from core import Status, utils, Coalition
from core.data.node import SortOrder, UploadStatus
from core.services.registry import ServiceRegistry
from core.translations import get_translation
from datetime import datetime, timedelta
from discord import app_commands, Interaction, SelectOption, ButtonStyle
from discord.ext import commands
from discord.ext.tasks import Loop
from discord.ui import Button, View, Select, Item, Modal, TextInput
from enum import Enum, auto
from fuzzywuzzy import fuzz
from packaging.version import parse, Version
from psycopg.rows import dict_row
from typing import cast, TYPE_CHECKING, Iterable, Any, Callable
from typing_extensions import deprecated

from .helper import get_all_players, is_ucid, format_string, cache_with_expiration

if TYPE_CHECKING:
    from core import Server, Player, Node, Instance, Plugin
    from services.bot import DCSServerBot


__all__ = [
    "DISCORD_FILE_SIZE_LIMIT",
    "PlayerType",
    "wait_for_single_reaction",
    "selection_list",
    "selection",
    "PagedSelectView",
    "yn_question",
    "populated_question",
    "check_roles",
    "holds_scope",
    "holds_admin_role",
    "member_ban_targets",
    "member_scope_tokens",
    "may_manage_server",
    "has_role",
    "has_roles",
    "app_has_role",
    "app_has_not_role",
    "app_has_roles",
    "app_has_not_roles",
    "app_has_dcs_version",
    "cmd_has_roles",
    "is_restricted",
    "restricted_check",
    "get_role_ids",
    "format_embed",
    "embed_to_text",
    "embed_to_simpletext",
    "create_warning_embed",
    "escape_string",
    "print_ruler",
    "match",
    "find_similar_names",
    "get_all_linked_members",
    "safe_start",
    "safe_cancel",
    "NodeTransformer",
    "InstanceTransformer",
    "ServerTransformer",
    "UserTransformer",
    "PlayerTransformer",
    "airbase_autocomplete",
    "get_cached_mission_list",
    "mission_autocomplete",
    "group_autocomplete",
    "date_autocomplete",
    "server_selection",
    "get_ephemeral",
    "get_command",
    "ConfigView",
    "ConfigModal",
    "DirectoryPicker",
    "NodeUploadHandler",
    "ServerUploadHandler",
    "DatabaseModal"
]

# Internationalisation
_ = get_translation('core')
# Logging
logger = logging.getLogger(__name__)

DISCORD_FILE_SIZE_LIMIT = 20 * 1024 * 1024

#: The most options one Discord select carries, and the largest ``max_values`` it accepts.
SELECT_LIMIT = 25


class PlayerType(Enum):
    """
    Defines the types of players.

    Attributes
    ----------
    ALL : PlayerType
        Represents Discord members and DCS players.
    PLAYER : PlayerType
        Represents DCS players only.
    MEMBER : PlayerType
        Represents Discord members only.
    HISTORY : PlayerType
        Represents historical DCS players.
    """
    ALL = auto()
    PLAYER = auto()
    MEMBER = auto()
    HISTORY = auto()


async def wait_for_single_reaction(interaction: discord.Interaction, message: discord.Message) -> discord.Reaction:
    def check_press(react: discord.Reaction, user: discord.Member):
        return (react.message.channel == interaction.channel) & (user == member) & (react.message.id == message.id)

    member = interaction.user
    pending_tasks = [
        asyncio.create_task(interaction.client.wait_for('reaction_add', check=check_press)),
        asyncio.create_task(interaction.client.wait_for('reaction_remove', check=check_press))
    ]

    done, pending = await asyncio.wait(pending_tasks, timeout=120, return_when=asyncio.FIRST_COMPLETED)

    # cancel pending tasks
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)

    if not done:
        raise TimeoutError

    react, _ = done.pop().result()
    return react


async def selection_list(
        interaction: discord.Interaction,
        data: list,
        embed_formatter,
        *,
        num: int = 5,
        marker: int = -1,
        marker_emoji='🔄',
        no_selection: bool = False
):
    """
    :param interaction: A discord.Interaction instance representing the interaction event.
    :param data: A list of data to display in the embeds.
    :param embed_formatter: A function that formats the data into an embed.
    :param num: An integer representing the number of data to display per page, default is 5.
    :param marker: An integer representing the marker index, default is -1.
    :param marker_emoji: A string representing the emoji for the marker, default is '🔄'.
    :param no_selection: A boolean indicating whether to have a selection or display only, default is False (selection).
    :return: An integer representing the index of the selected item, or -1 if no item is selected or an error occurs.

    This method is used to display a paginated selection list based on the given data. It sends embeds with reaction buttons for navigation and selection. The user can navigate through the
    * pages and select an item.

    Example usage:
    embeds = ["Embed 1", "Embed 1", "Embed 1", "Embed 1", "Embed 1", "Embed 1", "Embed 1", "Embed 1", "Embed 1"]
    await selection_list(bot, interaction, embeds, custom_embed_formatter, num=3)
    """
    message = None
    try:
        j = 0
        while len(data) > 0:
            max_i = (len(data) % num) if (len(data) - j * num) < num else num
            embed = embed_formatter(data[j * num:j * num + max_i],
                                    (marker - j * num) if marker in range(j * num, j * num + max_i + 1) else 0,
                                    marker_emoji)
            message = await interaction.followup.send(embed=embed)
            if j > 0:
                await message.add_reaction('◀️')
            if not no_selection:
                for i in range(1, max_i + 1):
                    if (j * num + i) != marker:
                        await message.add_reaction(chr(0x30 + i) + '\u20E3')
                    else:
                        await message.add_reaction(marker_emoji)
            await message.add_reaction('⏹️')
            if ((j + 1) * num) < len(data):
                await message.add_reaction('▶️')
            react = await wait_for_single_reaction(interaction, message)
            await message.delete()
            if react.emoji == '◀️':
                j -= 1
                message = None
            elif react.emoji == '▶️':
                j += 1
                message = None
            elif react.emoji == '⏹️':
                return -1
            elif react.emoji == marker_emoji:
                return marker - 1
            elif (len(react.emoji) > 1) and ord(react.emoji[0]) in range(0x31, 0x39):
                return (ord(react.emoji[0]) - 0x31) + j * num
        return -1
    except (TimeoutError, asyncio.TimeoutError):
        try:
            if message:
                await message.delete()
        except discord.NotFound:
            pass
        return -1


class SelectView(View):
    def __init__(
            self,
            *,
            placeholder: str | None,
            options: list[SelectOption],
            min_values: int | None,
            max_values: int | None
    ):
        super().__init__()
        self.result = None
        select: Select = cast(Select, self.children[0])
        select.placeholder = placeholder
        select.options = options
        self.result = next((x.value for x in options if x.default), None)
        select.min_values = min_values
        select.max_values = max_values

    @discord.ui.select()
    async def callback(self, interaction: Interaction, select: Select):
        if not interaction.response.is_done():
            await interaction.response.defer()
        if select.max_values > 1:
            self.result = select.values
        else:
            self.result = select.values[0]
        self.stop()

    @discord.ui.button(label='OK', style=ButtonStyle.green, custom_id='sl_ok')
    async def on_ok(self, interaction: Interaction, _: Button):
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label='Cancel', style=ButtonStyle.red, custom_id='sl_cancel')
    async def on_cancel(self, interaction: Interaction, _: Button):
        await interaction.response.defer()
        self.result = None
        self.stop()


def select_pages(options: list[SelectOption], size: int = SELECT_LIMIT) -> list[list[SelectOption]]:
    """*options* split into pages of at most *size*, in the order they were given."""
    return [options[index:index + size] for index in range(0, len(options), size)]


async def selection(interaction: discord.Interaction | commands.Context, *, title: str | None = None,
                    placeholder: str | None = None, embed: discord.Embed = None,
                    options: list[SelectOption], min_values: int | None = 1,
                    max_values: int | None = 1, ephemeral: bool | None = False) -> list | str |  int | None:
    """
    This function generates a selection menu on Discord with provided options.
    If only one option is present, it immediately returns that option's value.
    In the case of multiple options, this generates a selection menu in view form.
    Parameters are an interaction or command context, optional title, optional placeholder,
    optional discord embed, list of option selections, minimum and maximum selectable values,
    and an 'ephemeral' boolean to denote if the message should be user-only visible.
    On user selection confirmation, it returns selected result(s) or None if no confirmation.

    More than :data:`SELECT_LIMIT` options are drawn as pages of that size: one select carries 25
    at most, so a longer list cannot be sent as a single select at all. The pick keeps its ticks
    across pages and returns them in list order. ``min_values``/``max_values`` bound one page
    (Discord's own rule); a caller that needs a bound on the TOTAL checks the length of the list.
    """
    if not options:
        return None
    if len(options) == 1:
        return options[0].value
    if not embed and title:
        embed = discord.Embed(description=title, color=discord.Color.blue())
    paged = len(options) > SELECT_LIMIT
    bound = 1 if max_values is None else max_values
    view = (PagedSelectView(pages=select_pages(options), placeholder=placeholder,
                            min_values=1 if min_values is None else min_values, max_values=bound)
            if paged else
            SelectView(placeholder=placeholder, options=options, min_values=min_values, max_values=max_values))
    msg = None
    try:
        if isinstance(interaction, discord.Interaction):
            if interaction.response.is_done():
                msg = await interaction.followup.send(embed=embed, view=view, ephemeral=ephemeral)
            else:
                await interaction.response.send_message(embed=embed, view=view, ephemeral=ephemeral)
                msg = await interaction.original_response()
        else:
            msg = await interaction.send(embed=embed, view=view)
        if not await view.wait():
            if not paged:
                return view.result
            picked = view.result or []
            return picked if bound > 1 else (picked[0] if picked else None)
    finally:
        if msg:
            with suppress(discord.NotFound):
                await msg.delete()


class PagedSelectView(View):
    """A select whose options are spread over pages, keeping every tick across page changes.

    ``pages`` holds the options split into pages of at most 25 (one select's limit), listed in the
    order the caller wants the values back in. A tick is remembered per page and re-painted with
    ``SelectOption(default=True)`` whenever its page is drawn again, so a value ticked on page 1 is
    still ticked after paging away and back. A single-value pick (``max_values`` of 1) keeps only
    the LAST tick instead: one answer is what it may report. Options the caller passes with
    ``default=True`` start out ticked. ``result`` is ``None`` until OK is pressed (a timeout
    leaves it ``None``) and the picked values in LIST order after that — page order, then the
    option's order in its page — never click order.

    ``min_values``/``max_values`` bound ONE page's tick, Discord's own select semantics; a caller
    that needs a bound on the total checks the length of ``result``. Both bounds are clamped to the
    option count of the page being drawn, because Discord refuses a select whose ``max_values``
    exceeds its ``options`` ("Must be N or more in length") — a short last page would otherwise make
    the whole message unsendable. A single page draws no paging row, so the common case is a plain
    select with Clear, OK and Cancel.

    ``cancelled`` is ``False`` on construction and ``True`` only when the Cancel button was pressed;
    a cancel stops the view at once and leaves ``result`` ``None``, exactly like a timeout, so the
    flag is what tells the two apart. ``result`` keeps its meaning: ``None`` until OK, a list after.
    """

    #: Seconds the view accepts input for.
    TIMEOUT = 180

    def __init__(
            self,
            *,
            pages: list[list[SelectOption]],
            placeholder: str | None = None,
            min_values: int = 1,
            max_values: int = 1
    ):
        super().__init__(timeout=self.TIMEOUT)
        if not pages:
            raise ValueError('at least one page is required')
        for index, page in enumerate(pages):
            if not page:
                raise ValueError(f'page {index + 1} is empty')
            if len(page) > 25:
                raise ValueError(f'page {index + 1} holds more than 25 options ({len(page)})')
        self.result: list[str] | None = None
        self.cancelled: bool = False
        self._pages: list[list[SelectOption]] = [list(page) for page in pages]
        self._page: int = 0
        # A caller's pre-ticked options (``SelectOption(default=True)``) seed the ticks, so a pick
        # that opens on a suggested value still answers it when OK is pressed without a change.
        self._ticked: dict[int, set[str]] = {
            index: {option.value for option in page if option.default}
            for index, page in enumerate(self._pages)
        }
        self.picks.placeholder = placeholder
        self._min_values: int = 1 if min_values is None else min_values
        self._max_values: int = 1 if max_values is None else max_values
        if len(self._pages) == 1:
            for item in (self.prev_page, self.page_status, self.next_page):
                self.remove_item(item)
        self._paint()

    def chosen(self) -> list[str]:
        """The ticked values in LIST order: page order, then each option's order in its page."""
        chosen: list[str] = []
        for index, page in enumerate(self._pages):
            ticked = self._ticked[index]
            for option in page:
                if option.value in ticked and option.value not in chosen:
                    chosen.append(option.value)
        return chosen

    def _paint(self) -> None:
        """Redraw the current page and the paging row from the state the view keeps."""
        ticked = self._ticked[self._page]
        page = self._pages[self._page]
        self.picks.options = [
            SelectOption(label=option.label, value=option.value, description=option.description,
                         emoji=option.emoji, default=option.value in ticked)
            for option in page
        ]
        # Discord rejects a select whose bounds exceed the options it carries, so a page shorter
        # than the caller's bound is drawn with the page's own count.
        self.picks.max_values = min(self._max_values, len(page))
        self.picks.min_values = min(self._min_values, self.picks.max_values)
        self.page_status.label = (f'page {self._page + 1}/{len(self._pages)} · '
                                  f'{len(self.chosen())} chosen')
        self.prev_page.disabled = self._page == 0
        self.next_page.disabled = self._page == len(self._pages) - 1

    async def _edit(self, interaction: Interaction) -> None:
        self._paint()
        await interaction.response.edit_message(view=self)

    @discord.ui.select(row=0)
    async def picks(self, interaction: Interaction, select: Select):
        # A single-value pick carries ONE answer: a tick on another page replaces the one before it,
        # so the pick cannot report two values for a caller that asked for one.
        if self._max_values == 1:
            self._ticked = {index: set() for index in range(len(self._pages))}
        self._ticked[self._page] = set(select.values)
        await self._edit(interaction)

    @discord.ui.button(label='◀', style=ButtonStyle.secondary, row=1, custom_id='ps_prev')
    async def prev_page(self, interaction: Interaction, _: Button):
        if self._page > 0:
            self._page -= 1
        await self._edit(interaction)

    @discord.ui.button(label='page', style=ButtonStyle.secondary, row=1, disabled=True,
                       custom_id='ps_page')
    async def page_status(self, interaction: Interaction, _: Button):
        # Disabled, so this never runs: the button only shows the page number and the tick count.
        return

    @discord.ui.button(label='▶', style=ButtonStyle.secondary, row=1, custom_id='ps_next')
    async def next_page(self, interaction: Interaction, _: Button):
        if self._page < len(self._pages) - 1:
            self._page += 1
        await self._edit(interaction)

    def _lock(self) -> None:
        """Disable the select and every button, so no control can answer the pick twice."""
        for item in self.children:
            if isinstance(item, (Button, Select)):
                item.disabled = True

    @discord.ui.button(label='Clear', style=ButtonStyle.secondary, row=2, custom_id='ps_clear')
    async def clear_all(self, interaction: Interaction, _: Button):
        self._ticked = {index: set() for index in range(len(self._pages))}
        await self._edit(interaction)

    @discord.ui.button(label='OK', style=ButtonStyle.green, row=2, custom_id='ps_ok')
    async def confirm(self, interaction: Interaction, _: Button):
        self.result = self.chosen()
        self._lock()
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label='Cancel', style=ButtonStyle.red, row=2, custom_id='ps_cancel')
    async def cancel(self, interaction: Interaction, _: Button):
        self.cancelled = True
        self._lock()
        await interaction.response.defer()
        self.stop()

    async def on_timeout(self) -> None:
        """Leave the pick unconfirmed (``result`` stays ``None``) and lock the controls."""
        self.result = None
        self._lock()


class YNQuestionView(View):
    def __init__(self):
        super().__init__(timeout=120)
        self.result = None

    @discord.ui.button(label='Yes', style=ButtonStyle.green, custom_id='yn_yes')
    async def on_yes(self, interaction: Interaction, _: Button):
        await interaction.response.defer()
        self.result = True
        self.stop()

    @discord.ui.button(label='No', style=ButtonStyle.red, custom_id='yn_no')
    async def on_no(self, interaction: Interaction, _: Button):
        await interaction.response.defer()
        self.result = False
        self.stop()

    async def on_error(self, interaction: Interaction, error: Exception, item: Item[Any], /) -> None:
        interaction.client.log.exception(error)


async def yn_question(ctx: commands.Context | discord.Interaction, question: str, *,
                      message: str | None = None, embed: discord.Embed | None = None,
                      ephemeral: bool | None = True) -> bool | None:
    """
    :param ctx: The context in which the yn_question method is being called. It can be either a discord.py commands.Context object or a discord.Interaction object.
    :param question: The question to be displayed in the embedded message.
    :param message: An optional additional message to be displayed in the embedded message.
    :param embed: An optional embed to be used. If None, then a default embed will be used. Replaces question and message.
    :param ephemeral: An optional boolean value indicating whether the message should be ephemeral (only visible to the user who triggered it). Default is True.
    :return: A boolean value indicating the result of the yn_question. True if the user answered "Yes", False if the user answered "No".

    This method asks a yes/no question using an embedded message, with an optional additional message. It waits for the user to respond and returns their answer as a boolean value.
    If the ctx parameter is a discord.Interaction object, it is converted to a commands.Context object using ctx.client.get_context(ctx).
    The yn_question method uses a custom view called YNQuestionView to handle the interaction. An embedded message is sent with the specified question and optional message, along with two
    * buttons for "Yes" and "No". The view listens for the user's button clicks and returns the corresponding boolean value.
    """
    if not embed:
        embed = discord.Embed(color=discord.Color.red())
        if message is not None:
            embed.description = message
    embed.title = question
    if isinstance(ctx, discord.Interaction):
        ctx = await ctx.client.get_context(ctx)
    view = YNQuestionView()
    msg = await ctx.send(embed=embed, view=view, ephemeral=ephemeral)
    try:
        if not await view.wait():
            return view.result
    finally:
        if msg:
            with suppress(discord.NotFound):
                await msg.delete()


class PopulatedQuestionView(View):
    def __init__(self):
        super().__init__(timeout=120)
        self.result = None

    @discord.ui.button(label='Yes', style=ButtonStyle.green, custom_id='pl_yes')
    async def on_yes(self, interaction: Interaction, _: Button):
        await interaction.response.defer()
        self.result = 'yes'
        self.stop()

    @discord.ui.button(label='Later', style=ButtonStyle.primary, custom_id='pl_later', emoji='⏱')
    async def on_later(self, interaction: Interaction, _: Button):
        await interaction.response.defer()
        self.result = 'later'
        self.stop()

    @discord.ui.button(label='Cancel', style=ButtonStyle.red, custom_id='pl_cancel')
    async def on_cancel(self, interaction: Interaction, _: Button):
        await interaction.response.defer()
        self.stop()


async def populated_question(ctx: commands.Context | discord.Interaction, question: str, message: str | None = None,
                             ephemeral: bool | None = True) -> str | None:
    """
    Same as yn_question, but adds an option "Later". The usual use-case of this function is
    if people are flying atm, and you want to ask to trigger an action that would affect their experience (aka stop
    the server).

    :param ctx: The discord context or interaction object.
    :param question: The question to be displayed in the embed.
    :param message: An optional message to be displayed in the embed.
    :param ephemeral: Whether the interaction response should be ephemeral. Default is True.
    :return: The result of the user's response to the populated question. Returns None if the user does not respond.
    """
    embed = discord.Embed(title='People are flying!', description=question, color=discord.Color.red())
    if message is not None:
        embed.add_field(name=message, value='_ _')
    if isinstance(ctx, discord.Interaction):
        ctx = await ctx.client.get_context(ctx)
    view = PopulatedQuestionView()
    msg = await ctx.send(embed=embed, view=view, ephemeral=ephemeral)
    try:
        if not await view.wait():
            return view.result
    finally:
        if msg:
            with suppress(discord.NotFound):
                await msg.delete()


def check_roles(roles: Iterable[str | int], member: discord.Member | None = None) -> bool:
    """
    Check if a member has any of the specified roles.

    :param roles: An iterable containing either role names (string) or role IDs (integer).
    :param member: The discord.Member object to check roles for. Defaults to None.
    :return: A boolean value indicating whether the member has any of the specified roles. Returns False if member is None.
    """
    if not member or not isinstance(member, discord.Member):
        return False

    role_ids: set[int] = set()
    role_names: set[str] = set()
    for valid_role in roles:
        if isinstance(valid_role, int):
            role_ids.add(valid_role)
        elif isinstance(valid_role, str):
            role_names.add(valid_role)

    return any(role.id in role_ids or role.name in role_names for role in member.roles)


def holds_scope(managed_by: Iterable[Any] | None, scope_tokens: Iterable[Any] | None) -> bool:
    """True when a caller holding *scope_tokens* may see/act on a server with this ``managed_by``.

    THE rule, in one place. An empty ``managed_by`` means "no restriction" (True); otherwise the
    caller must hold one of the listed roles, matched on **either** an id or a name — the semantics
    :func:`check_roles` has always had, which is why a ``managed_by`` list may mix ids and names and
    a token set carries both.
    """
    if not managed_by:
        return True
    return not set(managed_by).isdisjoint(scope_tokens or ())


def member_scope_tokens(member) -> frozenset[Any]:
    """The comparison tokens of *member*: its role ids AND role names.

    Exactly the pair :func:`check_roles` builds from a member's roles, so a ``managed_by`` entry
    matches here iff it matched there. Read tolerantly (a member without ``roles`` — a headless
    double, a REST snapshot — yields nothing, which denies a restricted server rather than
    crashing).
    """
    tokens: set[Any] = set()
    for role in getattr(member, "roles", None) or ():
        role_id = getattr(role, "id", None)
        if isinstance(role_id, int) and not isinstance(role_id, bool):
            tokens.add(role_id)
        name = getattr(role, "name", None)
        if isinstance(name, str) and name:
            tokens.add(name)
    return frozenset(tokens)


def holds_admin_role(member, admin_roles: Iterable[Any] | None = None) -> bool:
    """True when *member* holds the bot's own configured Admin role.

    The ONE home of the Admin-role notion. *admin_roles* is ``bot.roles['Admin']`` — role ids and/or
    names — matched against the member's tokens the way a ``managed_by`` entry is matched
    (:func:`holds_scope`, via :func:`member_scope_tokens`), so a role NAME and a role ID both count.
    An empty *admin_roles* means the installation grants the role to nobody.
    """
    return not member_scope_tokens(member).isdisjoint(admin_roles or ())


def member_ban_targets(member, servers, admin_roles: Iterable[Any] | None = None) -> list[str]:
    """The servers a ban issued by *member* covers — the ONE member-derived ban scope.

    An issuer holding the bot's Admin role is UNRESTRICTED: the ban covers every server, so the
    answer is the EMPTY list — the bot-wide set — whatever any server's ``managed_by`` says.
    *admin_roles* is the bot's own configured Admin role (``bot.roles['Admin']``, role ids and/or
    names), matched against the member's roles by :func:`holds_admin_role`. An empty *admin_roles*
    means the installation grants the role to nobody.

    Every other issuer covers the servers whose ``managed_by`` names one of their roles. An issuer
    that tags none yields the empty list too: the two share the empty SET, but only the
    unrestricted issuer holds the licence to name any server — that is the caller's own
    ``[server.name]``, not this rule's.
    """
    tokens = member_scope_tokens(member)
    if holds_admin_role(member, admin_roles):
        return []
    return [name for name, server in servers.items()
            if (server.locals.get('managed_by') or [])
            and holds_scope(server.locals['managed_by'], tokens)]


def may_manage_server(managed_by, member, *, is_admin: bool,
                      admin_roles: Iterable[Any] | None = None) -> bool:
    """The Discord Server picker's rule, verbatim: the restriction applies to the admin class only.

    ``is_admin`` is the command's own check (the picker derives it from the command's first role
    check), and a non-admin caller passes — that asymmetry is Discord's behaviour and it is preserved
    here rather than "fixed".

    A caller holding the bot's own Admin role (*admin_roles*, role ids and/or names) is UNRESTRICTED:
    it passes whatever ``managed_by`` says, matching the console, where Admin is unscoped
    (``services/webservice/scope.py``). Only an admin-class caller that is NOT an Admin must hold one
    of *managed_by*'s entries.
    """
    if not is_admin:
        return True
    if holds_admin_role(member, admin_roles):
        return True
    return holds_scope(managed_by, member_scope_tokens(member))


@deprecated("Use app_has_role instead")
def has_role(role: str):
    """
    Decorator for non-application commands to check if the user has a specific role.

    Example usage:
    @utils.has_role('DCS Admin')

    :param role: The role to check.
    :return: A predicate function that checks if the user has the specified role.
    """
    def predicate(ctx: commands.Context) -> bool:
        return check_roles([role], ctx.author)

    predicate.role = role
    return commands.check(predicate)


def app_has_role(role: str):
    """
    Decorator for application commands to check if the user has a specific role.

    Example usage:
    @utils.app_has_role('DCS Admin')

    :param role: The role to check.
    :return: True if the user has the role, False otherwise.
    """
    def predicate(interaction: Interaction) -> bool:
        # The owner can run any command, independently of the role
        if (not interaction.client.node.locals.get('restrict_owner', False) and
                interaction.user.id == interaction.client.owner_id):
            return True

        return check_roles(interaction.client.roles[role], interaction.user)

    predicate.role = role
    return app_commands.check(predicate)


@deprecated("Use app_has_roles instead")
def has_roles(roles: list[str]):
    """
    Decorator for non-application commands to check if the user has one of the provided roles.

    Example usage:
    @utils.has_roles(['DCS', 'DCS Admin'])

    :param roles: A list of roles that should be checked for membership. Each role should be a string representing the name of the role.
    :return: A decorated function that can be used as a check for membership of the specified roles.
    """
    def predicate(ctx: commands.Context) -> bool:
        return check_roles(roles, ctx.author)

    predicate.roles = roles
    return commands.check(predicate)


def cmd_has_roles(roles: list[str]):
    """
    Check if the user associated with the interaction has any of the specified roles.
    Internal replacement function for command-overwrites, not to be used by API users.

    :param roles: A list of role names to check.
    :type roles: list[str]
    :return: A decorator function that applies the role check to an interaction.
    :rtype: function
    """
    def predicate(interaction: Interaction) -> bool:
        valid_roles = []
        for role in roles:
            mappings = interaction.client.roles.get(role)
            if mappings:
                valid_roles.extend(mappings)
            else:
                valid_roles.append(role)
        return check_roles(set(valid_roles), interaction.user)

    @functools.wraps(predicate)
    async def wrapper(interaction: Interaction):
        return predicate(interaction)

    cmd_has_roles.predicate = wrapper
    wrapper.roles = roles
    return cmd_has_roles


def is_restricted(interaction: discord.Interaction) -> bool:
    if interaction.client.node.locals.get('restrict_commands', False):
        if not interaction.client.node.locals.get('restrict_owner', False) and interaction.user.id == interaction.client.owner_id:
            return False
        return True
    return False


def restricted_check(interaction: discord.Interaction) -> bool:
    return not is_restricted(interaction)


def get_role_ids(plugin: Plugin, role_names) -> list[int]:
    role_ids = []
    if not isinstance(role_names, list):
        role_names = [role_names]

    for role in role_names:
        if isinstance(role, str) and not role.isnumeric():
            role_id = discord.utils.get(plugin.bot.guilds[0].roles, name=role)
            if role_id:
                role_ids.append(role_id.id)
            else:
                plugin.log.warning(f'Role "{role}" from {plugin.plugin_name}.yaml not found in Discord.')
        else:
            role_ids.append(role)
    return role_ids


def app_has_roles(roles: list[str]):
    """
    Decorator for application commands to check if the user has one of the provided roles.

    Example usage:
    @utils.app_has_roles(['DCS', 'DCS Admin'])

    :param roles: A list of roles that should be checked for membership. Each role should be a string representing the name of the role.
    :return: A decorated function that can be used as a check for membership of the specified roles.
    """
    def predicate(interaction: Interaction) -> bool:
        # The owner can run any command, independently of the role
        if (not interaction.client.node.locals.get('restrict_owner', False) and
                interaction.user.id == interaction.client.owner_id):
            return True

        valid_roles = set()
        for role in roles:
            valid_roles |= set(interaction.client.roles[role])
        return check_roles(valid_roles, interaction.user)

    predicate.roles = roles
    return app_commands.check(predicate)


def app_has_not_role(role: str):
    """
    Decorator for application commands to check if the user does not have the provided role.

    Example usage:
    @utils.app_has_not_role('Red')

    :param role: The role to check if the interaction does not have.
    :return: True if the interaction does not have the given role, False otherwise.
    """
    def predicate(interaction: Interaction) -> bool:
        return not check_roles(interaction.client[role], interaction.user)

    predicate.role = role
    return app_commands.check(predicate)


def app_has_not_roles(roles: list[str]):
    """
    Decorator for application commands to check if the user has none one of the provided roles.

    Example usage:
    @utils.app_has_not_roles(['Red'])

    :param roles: A list of role names that the interaction should not have.
    :return: A predicate function that checks if the interaction does not have any of the specified roles.
    """
    def predicate(interaction: Interaction) -> bool:
        invalid_roles = set()
        for role in roles:
            invalid_roles |= set(interaction.client.roles[role])
        return not check_roles(invalid_roles, interaction.user)

    predicate.roles = roles
    return app_commands.check(predicate)


def app_has_dcs_version(version: str):
    def predicate(interaction: Interaction) -> bool:
        if parse(interaction.client.node.dcs_version) < Version(version):
            raise app_commands.AppCommandError(
                _("You need at least DCS version {} to use this command!").format(version))
        return True

    return app_commands.check(predicate)


def format_embed(data: dict, **kwargs) -> discord.Embed:
    """
    :param data: A dictionary containing the data for formatting the embed.
    :param kwargs: Additional keyword arguments to be passed to the format_string function.
    :return: A discord.Embed object.

    This method takes in a dictionary 'data' and optional keyword arguments 'kwargs' to format and construct a discord.Embed object. The function returns the formatted embed.

    The 'data' dictionary contains the following optional keys:
    - 'color': The color of the embed. If not provided, defaults to discord.Color.blue().
    - 'title': The title of the embed.
    - 'description': The description of the embed.
    - 'img': A string representing the URL of an image to be set as the embed's main image.
    - 'image': A dictionary containing the URL of an image to be set as the embed's main image.
    - 'footer': The footer of the embed, which can be either a string or a dictionary with 'text' and 'icon_url' keys.
    - 'fields': A dictionary or a list of dictionaries representing the fields of the embed. Each dictionary can have 'name', 'value', and 'inline' keys.
    - 'author': A dictionary representing the author of the embed. It can have 'name', 'url', and 'icon_url' keys.
    - 'timestamp': A string representing a timestamp in the format '%Y-%m-%dT%H:%M:%S.%fZ'.

    The method constructs a discord.Embed object with the given color. It then sets the title, description, image, footer, fields, author, and timestamp properties based on the provided
    * data.

    Example usage:

    data = {
        'color': 3430907, (#3498DB = blue)
        'title': 'Hello World',
        'description': 'This is an example embed',
        'footer': {
            'text': 'Example Footer',
            'icon_url': 'https://example.com/footer_icon.png',
        },
        'fields': [
            {
                'name': 'Field 1',
                'value': 'Value 1',
                'inline': True,
            },
            {
                'name': 'Field 2',
                'value': 'Value 2',
                'inline': False,
            },
        ],
    }

    embed = format_embed(data)
    """
    color = int(data.get('color', discord.Color.blue()))
    embed = discord.Embed(color=color)
    if 'title' in data:
        embed.title = format_string(data['title'], **kwargs) or '_ _'
    if 'description' in data:
        embed.description = format_string(data['description'], **kwargs) or '_ _'
    if 'img' in data and isinstance(data['img'], str):
        embed.set_image(url=format_string(data['img'], **kwargs))
    if 'image' in data and isinstance(data['image'], dict):
        if 'url' in data['image']:
            embed.set_image(url=format_string(data['image']['url'], **kwargs))
    if 'footer' in data:
        if isinstance(data['footer'], str):
            embed.set_footer(text=format_string(data['footer'], **kwargs))
        else:
            text = format_string(data['footer']['text'], **kwargs) if 'text' in data['footer'] else None
            icon_url = format_string(data['footer']['icon_url'], **kwargs) if 'icon_url' in data['footer'] else None
            embed.set_footer(text=text, icon_url=icon_url)
    if 'fields' in data:
        if isinstance(data['fields'], dict):
            for name, value in data['fields'].items():
                embed.add_field(name=format_string(name, **kwargs) or '_ _',
                                value=format_string(value, **kwargs) or '_ _')
        elif isinstance(data['fields'], list):
            for field in data['fields']:
                name = format_string(field['name'], **kwargs) if 'name' in field else None
                value = format_string(field['value'], **kwargs) if 'value' in field else None
                inline = field['inline'] if 'inline' in field else False
                embed.add_field(name=name or '_ _', value=value or '_ _', inline=inline)
    if 'author' in data:
        name = format_string(data['author']['name'], **kwargs) if 'name' in data['author'] else None
        url = format_string(data['author']['url'], **kwargs) if 'url' in data['author'] else None
        icon_url = format_string(data['author']['icon_url'], **kwargs) if 'icon_url' in data['author'] else None
        embed.set_author(name=name, url=url, icon_url=icon_url)
    if 'timestamp' in data:
        embed.timestamp = datetime.strptime(format_string(data['timestamp'], **kwargs), '%Y-%m-%dT%H:%M:%S.%fZ')
    return embed


def embed_to_text(embed: discord.Embed) -> str:
    """

    :param embed: A discord.Embed object representing the embed content.
    :return: A string containing the formatted text representation of the embed.

    This method takes a discord.Embed object and converts it into a formatted text representation. The resulting string can be used for displaying the embed content in plain text.

    """
    def rows(line: str) -> list[str]:
        return line.splitlines()

    message = []
    if embed.title:
        message.append(embed.title.upper())
    if embed.description:
        message.append(embed.description)
    message.append('')
    row = len(message)
    message.append('')
    col = 0
    pos = [0, 0]
    for field in embed.fields:
        name = field.name if field.name != '_ _' else ''
        if not field.inline:
            if len(message[row]) > 0:
                message.append('')
            message[row] += name
            col = 0
            pos = [0, 0]
            row = len(message)
            message.append('')
            continue
        if col > 0:
            message[row] += ' ' * (pos[col - 1] - len(message[row])) + '| '
        message[row] += name
        if col < 2:
            pos[col] = len(message[row]) + 1
        value = field.value if field.value != '_ _' else ''
        lines = rows(value)
        if len(message) < (row + len(lines) + 1):
            for i in range(len(message), row + len(lines) + 1):
                message.append('')
        for j in range(0, len(lines)):
            if col > 0:
                message[row + 1 + j] += ' ' * (pos[col - 1] - len(message[row + 1 + j])) + '| '
            message[row + 1 + j] += lines[j]
            if col < 2 and (len(message[row + 1 + j]) + 1) > pos[col]:
                pos[col] = len(message[row + 1 + j]) + 1
        if field.inline:
            col += 1
            if col == 3:
                row = len(message)
                col = 0
                pos = [0, 0]
                message.append('')
    return '\n'.join(message)


def embed_to_simpletext(embed: discord.Embed) -> str:
    """

    :param embed: discord.Embed object containing the content to be converted to simple text format.
    :return: A string representing the content of the embed in simple text format.

    This method takes a discord.Embed object as input and converts its content into a simple text format. The resulting text will include the title (if present), description, fields (including
    * their names and values), and footer (if present) of the embed, formatted as plain text. If a field is marked as inline in the embed, its name and value will be joined by a '|', otherwise
    *, they will be separated by a new line.

    Example usage:
        embed = discord.Embed(title="Example Embed", description="This is an example embed.")
        simple_text = embed_to_simpletext(embed)
        print(simple_text)

    Output:
        EXAMPLE EMBED
        ============
        This is an example embed.

    In addition to handling regular fields, the method also supports special fields that start with '▬'. These fields are treated as separators and are included in the resulting text as
    *-is.
    """
    message = ''
    if embed.title:
        message += embed.title.upper() + '\n' + '=' * len(embed.title) + '\n'
    if embed.description:
        message += embed.description + '\n'
    message += '\n'
    for field in embed.fields:
        name = field.name if field.name != '_ _' else ''
        value = field.value if field.value != '_ _' else ''
        if name and value:
            if field.inline:
                message += name + ': ' + ' | '.join(value.splitlines()) + '\n'
            else:
                message += name + '\n' + value + '\n'
        elif name.startswith('▬'):
            message += name
        else:
            message += name + value + '\n'
        if not field.inline:
            message += '\n'
    if embed.footer and embed.footer.text:
        message += '\n' + embed.footer.text
    return message


def create_warning_embed(title: str, text: str | None = None,
                         fields: list[tuple[str, str]] | None = None) -> discord.Embed:
    embed = discord.Embed(title=title, color=discord.Color.yellow())
    if text:
        embed.description = text
    embed.set_thumbnail(url="https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/warning.png?raw=true")
    if fields:
        for name, value in fields:
            embed.add_field(name=name, value=value)
    return embed


def escape_string(msg: str) -> str:
    """
    Escape special characters in a given string to display them in Discord.

    :param msg: The string to escape.
    :return: The escaped string.
    :rtype: str
    """
    return re.sub(r"([\\_*~`|>#+\-={}!.\[\]()])", r"\\\1", msg)


def print_ruler(*, ruler_length: int = 34, header: str = '') -> str:
    if header:
        header = ' ' + header + ' '
    filler = int((ruler_length - len(header) / 2.5) / 2)
    if filler <= 0:
        filler = 1
    return '▬' * filler + header + '▬' * filler


def normalize_name(name: str | None = None) -> str | None:
    if not name:
        return None
    # removes content surrounded by non-word characters at the beginning or end of string
    name = re.sub(r"^\s*[\W_]+[\w\s\-\.]*[\W_]+\s*|\s*[\W_]+[\w\s\-\.]*[\W_]+\s*$", "", name)
    return name.strip().lower()


def match(name: str, member_list: list[discord.Member], min_score: int = 70) -> discord.Member | None:
    """
    Match the given name with members in the member_list based on fuzzy string matching.

    :param name: The name to match.
    :param member_list: The list of discord.Member objects to match against.
    :param min_score: The minimum score required for a match. Defaults to 70.
    :return: The discord.Member object with the best match, or None if no match is found.
    """
    # we do not want to match the DCS standard names
    if name in [
        'Player',
        'Joueur',
        'Spieler',
        'Игрок',
        'Jugador',
        '玩家',
        'Hráč',
        '플레이어'
    ]:
        return None

    name = normalize_name(name)
    if not name:
        return None

    weights = [3, 2, 1]
    user_lists = [
        [normalize_name(getattr(member, attr)) for member in member_list]
        for attr in ['display_name', 'global_name', 'name']
    ]
    max_score = 0
    best_match_index = None

    for user_list, weight in zip(user_lists, weights):
        for idx, user in enumerate(user_list):
            if not user:
                continue
            score = fuzz.ratio(name, user) * weight
            if score > max_score and score >= min_score:
                best_match_index = idx
                max_score = score

    return member_list[best_match_index] if best_match_index is not None else None


def find_similar_names(list1: list[str], list2: list[str], threshold: int = 90) -> list[tuple[str, str, int]]:
    """
    Compare two lists of usernames and find similar matches using fuzzy string matching.

    Args:
        list1: First list of usernames
        list2: Second list of usernames
        threshold: Minimum similarity score (0-100) to consider names as similar
                  Default is 90 for high confidence matches

    Returns:
        List of tuples containing (name1, name2, similarity_score)
    """
    similar_names = []

    for name1 in list1:
        for name2 in list2:
            # Calculate similarity ratio
            similarity = fuzz.ratio(name1.lower(), name2.lower())

            # If similarity is above threshold, add to results
            if similarity >= threshold:
                similar_names.append((name1, name2, similarity))

    # Sort results by similarity score in descending order
    similar_names.sort(key=lambda x: x[2], reverse=True)
    return similar_names


async def get_all_linked_members(
    interaction: discord.Interaction,
    search: str | None = None,
) -> list[discord.Member]:
    """Return up to 25 members that are linked in the `players` table
    and (optionally) whose display name contains *search*.

    The function streams rows from the DB, looks up each member in the
    guild cache and stops as soon as 25 matches have been found.
    """
    if not interaction.client.intents.members:
        return []

    search_lc = search.lower() if search else None

    results: list[discord.Member] = []

    async with interaction.client.apool.connection() as conn:
        sql = "SELECT DISTINCT discord_id, ucid FROM players WHERE discord_id <> -1"
        if is_ucid(search_lc):
            sql += ' AND ucid = %(ucid)s'

        async for row in await conn.execute(sql, {"ucid": search_lc}):
            mid = row[0]
            ucid = row[1]

            member = interaction.client.guilds[0].get_member(mid)
            if not member:
                continue  # member not there – skip

            if search_lc and not (search_lc in member.display_name.lower() or search_lc in ucid):
                continue

            results.append(member)
            if len(results) == 25:
                break

    return results


def safe_start(loop: Loop):
    if not loop.is_running():
        loop.start()


async def safe_cancel(loop: Loop):
    loop.cancel()
    task = loop.get_task()
    if task:
        with suppress(asyncio.CancelledError):
            await task


class ServerTransformer(app_commands.Transformer):
    """
    A transformer for Discord application commands that handles server selection.

    This class converts string inputs into Server objects and provides autocomplete
    functionality for server selection in slash commands.

    Attributes:
        status (list[Status]): Optional list of status values to filter servers by.
        maintenance (bool): Optional filter for servers in maintenance mode.

    Example:
        ```python
        @app_commands.command(name="restart")
        async def restart_server(
            interaction: discord.Interaction,
            server: app_commands.Transform[Server, ServerTransformer(status=[Status.RUNNING])]
        ):
            # Command will only show running servers in autocomplete
            await server.restart()
        ```
    """

    def __init__(self, *, status: list[Status] = None, maintenance: bool = None):
        super().__init__()
        self.status: list[Status] | None = status
        self.maintenance = maintenance

    @staticmethod
    def is_admin(interaction: discord.Interaction) -> bool:
        with (suppress(Exception)):
            if getattr(interaction.command.checks[0], 'role', False) and interaction.command.checks[0].role == 'DCS Admin':
                return True
            elif getattr(interaction.command.checks[0], 'roles', False) and 'DCS Admin' in interaction.command.checks[0].roles:
                return True
        return False

    @staticmethod
    def configured_admin_roles(interaction: discord.Interaction) -> Iterable[Any] | None:
        """The bot's own configured Admin role (``bot.roles['Admin']``, role ids and/or names).

        ``None`` when the client carries no ``roles`` mapping (a headless double, a plain client):
        the caller then falls back to the ``managed_by`` rule, never crashing.
        """
        roles = getattr(interaction.client, "roles", None)
        return roles.get("Admin") if isinstance(roles, dict) else None

    async def transform(self, interaction: discord.Interaction, value: str | None) -> Server:
        """
        Converts a server name into a Server object.

        Args:
            interaction: The interaction context
            value: The server name to convert

        Returns:
            The corresponding Server object

        Raises:
            app_commands.TransformerError: If server not found
        """
        if value:
            server = interaction.client.servers.get(value)
            is_admin = self.is_admin(interaction)

            # The restriction is the shared `may_manage_server` rule (services/webservice/scope.py),
            # NOT a re-statement of it: a non-admin caller is not restricted here at all, a caller
            # holding the bot's Admin role is UNRESTRICTED (matching the console), and any other
            # admin-class caller may only name a server whose `managed_by` roles they hold.
            if not server or not may_manage_server(server.locals.get('managed_by'), interaction.user,
                                                   is_admin=is_admin,
                                                   admin_roles=self.configured_admin_roles(interaction)):
                raise app_commands.TransformerError(value, self.type, self)
        else:
            server = interaction.client.get_server(interaction)
        return server

    async def autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        """
        Provides server name suggestions for autocomplete.

        Filters servers based on status, maintenance mode, and user input.
        Only shows servers the user has permission to access.

        Args:
            interaction: The interaction context
            current: Current text input by user

        Returns:
            List of server name suggestions (max 25)
        """
        if not await interaction.command._check_can_run(interaction):
            return []
        try:
            server: Server | None = interaction.client.get_server(interaction)
            is_admin = self.is_admin(interaction)
            admin_roles = self.configured_admin_roles(interaction)
            current_lc = current.casefold() if current else None

            if (not current_lc and server and server.status != Status.UNREGISTERED and
                    (not self.status or server.status in self.status)):
                return [app_commands.Choice[str](name=server.name, value=server.name)]

            choices: list[app_commands.Choice[str]] = []
            for name, value in interaction.client.servers.items():
                if value.status == Status.UNREGISTERED:
                    continue
                if self.status and value.status not in self.status:
                    continue
                if self.maintenance and value.maintenance != self.maintenance:
                    continue
                if current_lc and current_lc not in name.casefold():
                    continue
                if not may_manage_server(value.locals.get('managed_by'), interaction.user,
                                         is_admin=is_admin, admin_roles=admin_roles):
                    continue

                choices.append(app_commands.Choice[str](name=name, value=name))
                if len(choices) == 25:
                    break

            return choices
        except Exception as ex:
            interaction.client.log.exception(ex)
            return []


class NodeTransformer(app_commands.Transformer):
    """
    A class for transforming interaction values to Node objects and providing autocomplete choices for Nodes.

    """
    async def transform(self, interaction: discord.Interaction, value: str | None) -> Node:
        if value:
            return interaction.client.node.all_nodes.get(value)
        else:
            return interaction.client.node

    async def autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not await interaction.command._check_can_run(interaction):
            return []
        try:
            all_nodes = [interaction.client.node.name]
            all_nodes.extend(await interaction.client.node.get_active_nodes())
            return [
                app_commands.Choice[str](name=x, value=x)
                for x in all_nodes
                if not current or current.casefold() in x.casefold()
            ][:25]
        except Exception as ex:
            interaction.client.log.exception(ex)
            return []


class InstanceTransformer(app_commands.Transformer):
    """
    A class for transforming interaction values to Instance objects and providing autocomplete choices for Instances.

    """
    def __init__(self, *, unused: bool = False):
        super().__init__()
        self.unused = unused

    async def transform(self, interaction: discord.Interaction, value: str | None) -> Instance | None:
        if value:
            node: Node = await NodeTransformer().transform(interaction, interaction.namespace.node)
            if not node:
                return None
            return node.instances.get(value)
        elif len(interaction.client.node.instances) == 1:
            return next(iter(interaction.client.node.instances.values()))
        else:
            return None

    async def autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not await interaction.command._check_can_run(interaction):
            return []
        try:
            node: Node = await NodeTransformer().transform(interaction, interaction.namespace.node)
            if not node:
                return []
            if self.unused:
                all_instances = await node.find_all_instances()
                instances = [
                    instance for instance in all_instances.keys()
                    if instance not in node.instances
                ]
            else:
                instances = list(node.instances.keys())
            return [
                app_commands.Choice[str](name=x, value=x)
                for x in instances
                if not current or current.casefold() in x.casefold()
            ][:25]
        except Exception as ex:
            interaction.client.log.exception(ex)
            return []


async def airbase_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    """
    Autocompletion for airbases that are in your current mission.
    """
    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        server: Server = await ServerTransformer().transform(interaction, interaction.namespace.server)
        if not server or not server.current_mission:
            return []
        coalition = interaction.namespace.coalition or Coalition.ALL.value
        match coalition:
            case 'neutral': coalition_id = 0
            case 'red': coalition_id = 1
            case 'blue': coalition_id = 2
            case _: coalition_id = None

        return [
            app_commands.Choice[int](
                name="{}".format(x['name'] if x.get('type', '') != 'FARP' else f"FARP {x['name']}"),
                value=idx
            )
            for idx, x in enumerate(server.current_mission.airbases)
            if (not coalition_id or x['coalition'] == coalition_id)
               and (
                    not current or current.casefold() in x['name'].casefold()
                    or current.casefold() in x.get('code', x.get('type')).casefold()
               )
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


@cache_with_expiration(expiration=10)
async def get_cached_mission_list(server: Server) -> list[str]:
    return await server.getMissionList()


async def mission_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    """
    Autocompletion of mission names from the current mission list of a server that has to be provided as an earlier
    parameter to the application command. The mission list can only be obtained by people with the DCS Admin role.
    """
    def get_name(base_dir: str, path: str):
        try:
            name = os.path.relpath(utils.logical_mission_path(str(path)), base_dir)[:-4]
            if len(name) > 100:
                raise ValueError("Mission name exceeds maximum length")
            return name
        except ValueError:
            return (os.path.basename(path)[:-4])[:100]

    if not await interaction.command._check_can_run(interaction):
        return []
    try:
        server: Server = await ServerTransformer().transform(interaction, interaction.namespace.server)
        if not server:
            return []

        current_lc = current.casefold() if current else None
        base_dir = await server.get_missions_dir()
        choices: list[app_commands.Choice[int]] = []

        for idx, path in enumerate(await get_cached_mission_list(server)):
            name = get_name(base_dir, path)
            if current_lc and current_lc not in name.casefold():
                continue
            choices.append(app_commands.Choice[int](name=name, value=idx))

        return sorted(choices, key=lambda choice: choice.name)[:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def group_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    # is a user is not allowed to run the interaction, they are not allowed to see the autocompletions also
    if not await interaction.command._check_can_run(interaction):
        return []
    server: Server = await ServerTransformer().transform(interaction, interaction.namespace.server)
    return [
        app_commands.Choice[str](name=group_name, value=group_name)
        for group_name in set(player.group_name for player in server.get_active_players() if player.group_id != 0)
        if not current or current.casefold() in group_name
    ][:25]


async def date_autocomplete(_interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    def get_date_range(date: str):
        try:
            end_date = datetime.strptime(date, '%Y-%m-%d')
        except ValueError:
            end_date = datetime.now()
        for days_back in range(25):
            yield end_date - timedelta(days=days_back)

    return [
        app_commands.Choice[str](name=x.strftime('%Y-%m-%d'), value=x.strftime('%Y-%m-%d'))
        for x in get_date_range(current)
    ][:25]


class UserTransformer(app_commands.Transformer):
    """
    A class for transforming interaction values to either discord.Member or ucid (str) objects and providing autocomplete choices for users.

    Parameters:
    - sel_type: The type of user to select. Default is PlayerType.ALL.
    - linked: Optional boolean value to specify whether to select only linked users. Default is None.
    """
    def __init__(self, *, sel_type: PlayerType = PlayerType.ALL, linked: bool | None = None,
                 watchlist: bool | None = None):
        super().__init__()
        self.sel_type = sel_type
        self.linked = linked
        self.watchlist = watchlist

    async def transform(self, interaction: discord.Interaction, value: str) -> discord.Member | str | None:
        if value:
            if is_ucid(value):
                if self.sel_type in [PlayerType.ALL, PlayerType.MEMBER]:
                    return await interaction.client.get_member_by_ucid(value) or value
                else:
                    return value
            elif value.isnumeric():
                return await interaction.client.get_member(int(value))
            else:
                return None
        else:
            return interaction.user

    async def autocomplete(self, interaction: Interaction, current: str) -> list[app_commands.Choice[str]]:
        # is a user is not allowed to run the interaction, they are not allowed to see the autocompletions also
        if not await interaction.command._check_can_run(interaction):
            return []
        # only Admin and DCS Admin should be allowed to see ucids at all
        show_ucid = utils.check_roles(interaction.client.roles['DCS Admin'], interaction.user)
        ret = []
        if self.sel_type in [PlayerType.ALL, PlayerType.PLAYER]:
            ret.extend([
                app_commands.Choice[str](
                    name='✈ ' + name + (' (' + ucid + ')' if show_ucid else ''),
                    value=ucid
                )
                for ucid, name in get_all_players(interaction.client, self.linked, self.watchlist, search=current)
            ][:25])
        # we do not add linked accounts if the result above fills the return list already
        if len(ret) < 25 and self.sel_type in [PlayerType.ALL, PlayerType.MEMBER] and (self.linked is None or self.linked):
            ret.extend([
                app_commands.Choice[str](
                    name='@' + member.display_name,
                    value=str(member.id)
                )
                for member in await get_all_linked_members(interaction, search=current)
            ][:25])
        return ret[:25]


class PlayerTransformer(app_commands.Transformer):
    """

    """
    def __init__(self, *, active: bool | None = None, watchlist: bool | None = None, vip: bool | None = None):
        super().__init__()
        self.active = active
        self.watchlist = watchlist
        self.vip = vip

    async def transform(self, interaction: discord.Interaction, value: str) -> Player | None:
        server: Server = await ServerTransformer().transform(interaction, interaction.namespace.server)
        return server.get_player(ucid=value, active=self.active)

    async def autocomplete(self, interaction: Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not await interaction.command._check_can_run(interaction):
            return []
        try:
            current_lc = current.casefold() if current else None
            if self.active:
                server: Server = await ServerTransformer().transform(interaction, interaction.namespace.server)
                if not server:
                    return []
                return [
                    app_commands.Choice[str](name=x.name, value=x.ucid)
                    for x in server.get_active_players()
                    if ((not self.watchlist or x.watchlist == self.watchlist) and (not self.vip or x.vip == self.vip)
                        and (not current_lc or current_lc in x.name.casefold() or current_lc in x.ucid))
                ][:25]
            else:
                return [
                    app_commands.Choice[str](name=f"{ucid} ({name})", value=ucid)
                    for ucid, name in get_all_players(interaction.client, self.watchlist, self.vip, search=current_lc)
                ][:25]
        except Exception as ex:
            interaction.client.log.exception(ex)
            return []


def _server_filter(_server: Server) -> bool:
    return True


async def server_selection(
        bot: DCSServerBot,
        interaction: discord.Interaction | commands.Context,
        *,
        title: str,
        multi_select: bool | None = False,
        ephemeral: bool | None = True,
        filter_func: Callable[[Server], bool] | None = _server_filter
) -> Server | list[Server] | None:
    if not filter_func:
        filter_func = _server_filter

    all_servers = bot.get_servers(
        manager=interaction.user if isinstance(interaction, discord.Interaction) else interaction.author
    )
    if not all_servers:
        return []
    elif len(all_servers) == 1:
        try:
            return [next(x for x in all_servers.values() if filter_func(x))]
        except StopIteration:
            return []
    if multi_select:
        max_values = len(all_servers)
    else:
        max_values = 1
    server: Server | None = None
    if isinstance(interaction, discord.Interaction):
        server = bot.get_server(interaction)
    s = await selection(interaction, title=title,
                        options=[
                            SelectOption(label=x.name, value=x.name, default=(
                                True if server and server == x else
                                True if not server and idx == 0 else
                                False
                            )) for idx, x in enumerate(all_servers.values()) if filter_func(x)
                        ],
                        max_values=max_values, ephemeral=ephemeral)
    if isinstance(s, list):
        return [all_servers[x] for x in s]
    elif s:
        return all_servers[s]
    return None


def get_ephemeral(interaction: discord.Interaction) -> bool:
    """
    Can be used to determine whether a message should be hidden in the current context or not.
    Usually, you want to hide admin messages in a public context.

    Sample:
        await interaction.response.send_message("This message should be hidden in public.", ephemeral=utils.get_ephemeral(interaction))


    :param interaction: The discord Interaction object representing the interaction event.
    :return: A boolean value indicating whether the message will be sent as ephemeral or not.

    """
    bot: DCSServerBot = interaction.client
    server: Server = bot.get_server(interaction)
    # we will be ephemeral when we are called in public
    if not server:
        return True
    admin_channel = bot.get_admin_channel(server)
    return not admin_channel == interaction.channel


async def get_command(bot: DCSServerBot, *, name: str,
                      group: str | None = None) -> app_commands.AppCommand | app_commands.AppCommandGroup:
    for cmd in await bot.tree.fetch_commands(guild=bot.guilds[0]):
        if group is not None and cmd.options and isinstance(cmd.options[0], app_commands.AppCommandGroup):
            if group != cmd.name:
                continue
            for inner in cmd.options:
                if inner.name == name:
                    return inner
        elif group is None and cmd.name == name:
            return cmd
    raise app_commands.CommandNotFound(name, [group] if group else [])


class ConfigView(View):
    def __init__(self, title: str, config: dict[str, ConfigModal]):
        super().__init__(timeout=300)
        self.title = title
        self.config = config
        self.retval = {}
        for name in config.keys():
            button = Button(label=name, style=ButtonStyle.primary)
            button.callback = lambda interaction, n=name: self.callback(interaction, n)
            self.add_item(button)
            self.retval[name] = self.config[name].value
        button = Button(label="Save", style=ButtonStyle.green)
        button.callback = self.save
        self.add_item(button)
        button = Button(label="Cancel", style=ButtonStyle.secondary)
        button.callback = self.cancel
        self.add_item(button)
        self.validate()

    def render(self) -> discord.Embed:
        embed = discord.Embed(title=self.title, color=discord.Color.blue())
        embed.description = _("Press the buttons below to change the configuration.")
        missing = self.validate()
        if missing:
            embed.add_field(name=_("The following values are required and missing:"), value="_ _", inline=False)
            for name, fields in missing.items():
                embed.add_field(name=name, value='\n'.join(fields))
        else:
            embed.set_footer(text=_('Press "Save" when ready.'))
        return embed

    def validate(self) -> dict[str, list]:
        ret = {}
        for name, modal in self.config.items():
            v = modal.validate()
            if v:
                ret[name] = v

        if not ret:
            # noinspection PyUnresolvedReferences
            self.children[-2].disabled = False
        else:
            # noinspection PyUnresolvedReferences
            self.children[-2].disabled = True
        return ret

    async def callback(self, interaction: discord.Interaction, name: str):
        modal = self.config[name]
        await interaction.response.send_modal(modal)
        if await modal.wait():
            return
        await interaction.edit_original_response(embed=self.render(), view=self)

    async def save(self, interaction: discord.Interaction):
        await interaction.response.defer()
        for name, modal in self.config.items():
            self.retval[name] = modal.value
        self.stop()

    async def cancel(self, interaction: discord.Interaction):
        await interaction.response.defer()
        self.retval = None
        self.stop()


class DefaultSelect(discord.ui.Select):
    @property
    def values(self) -> list[str]:
        if not super().values:
            value = next((x.value for x in self.options if x.default), None)
            if value:
                return [value]
            else:
                return []
        return super().values


class ConfigModal(Modal):
    def __init__(self, title: str, config: dict, old_values: dict | None = None, ephemeral: bool = False):
        super().__init__(title=title)
        self.ephemeral = ephemeral
        self.config = config
        self.setup(old_values or {})
        self.value = self.get_value()

    def setup(self, old_values: dict):
        for k, v in self.config.items():
            if v.get('type') in [int, str, float, datetime]:
                component = discord.ui.TextInput(
                    custom_id=k,
                    style=discord.TextStyle(v.get('style', 1)),
                    placeholder=v.get('placeholder'),
                    default=self.parse(old_values.get(k)) if old_values.get(k) is not None else self.parse(v.get('default', '')),
                    required=v.get('required', False),
                    min_length=v.get('min_length'),
                    max_length=v.get('max_length')
                )
            elif v.get('type') == list:
                component = DefaultSelect(
                    custom_id=k,
                    placeholder=v.get('placeholder'),
                    options=[
                        SelectOption(label=x, value=x, default=(old_values.get(k, v.get('default')) == x))
                        for x in v.get('options', [])
                    ],
                    min_values=v.get('min_values', 1),
                    max_values=v.get('max_values', 1),
                    required=v.get('required', False)
                )
            elif v.get('type') == bool:
                component = discord.ui.Checkbox(
                    custom_id=k,
                    default=old_values.get(k) or v.get('default', False)
                )
            else:
                raise ValueError(f"{v.get('type')} is not a valid config type!")

            self.add_item(discord.ui.Label(
                text=v.get('label'),
                component=component
            ))

    def get_value(self) -> dict:
        # noinspection PyUnresolvedReferences
        return {
            v.component.custom_id: self.unparse(
                v.component.value if getattr(v.component, 'value', None) is not None else v.component.values[0],
                self.config[v.component.custom_id].get('type')
            )
            for v in self.children
            if (
                (v.component.value.strip() if isinstance(v.component.value, str) else v.component.value is not None)
                if getattr(v.component, 'value', None) is not None else v.component.values
            )
        }

    @staticmethod
    def parse(value: Any) -> str:
        if isinstance(value, bool):
            return 'true' if value else 'false'
        elif isinstance(value, datetime):
            return value.strftime('%Y-%m-%d %H:%M:%S')
        return str(value)

    @staticmethod
    def unparse(value: Any, t: type = None) -> Any:
        if not t or t == str:
            return value
        elif value is None:
            return None
        elif t == int:
            return int(value)
        elif t == float:
            return float(value)
        elif t == bool and isinstance(value, str):
            if value.lower() == 'true':
                return True
            elif value.lower() == 'false':
                return False
            else:
                raise ValueError(f"{value} is not a boolean!")
        return value

    def validate(self) -> list:
        missing = []
        for v in self.children:
            # noinspection PyUnresolvedReferences
            if getattr(v.component, 'required', False):
                if isinstance(v.component, discord.ui.Select):
                    for option in v.component.options:
                        if option.default:
                            break
                elif not (getattr(v.component, 'value', None) or getattr(v.component, 'values', None)):
                    # noinspection PyUnresolvedReferences
                    missing.append(v.component.custom_id)
        return missing

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=self.ephemeral)
        self.value = self.get_value()
        self.stop()

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(f"An error occurred: {error}", ephemeral=True)
        else:
            await interaction.response.send_message(f"An error occurred: {error}", ephemeral=True)
        self.stop()


class DirectoryPicker(discord.ui.View):

    def __init__(self, node: Node, base_dir: str, ignore: list[str] | None = None):
        super().__init__()
        self.node = node
        self.base_dir = base_dir
        self.dir = None
        self.ignore = ignore or []

    @property
    def directory(self) -> str:
        if self.dir:
            return os.path.join(self.base_dir, self.dir)
        else:
            return self.base_dir

    @property
    def rel_path(self) -> str:
        rel_dir = os.path.basename(self.base_dir)
        if self.dir:
            rel_dir = os.path.join(rel_dir, self.dir)
        return rel_dir

    async def render(self, init=False) -> discord.Embed | None:
        embed = discord.Embed(color=discord.Color.blue())
        embed.title = f"Current Directory: {self.rel_path}"
        if await self.create_select():
            options = cast(Select, self.children[0]).options
            embed.description = (
                "Your directory contains sub-directories:\n"
                "```"
                f"\n{os.path.basename(self.rel_path)}"
                "\n{}"
                "\n```"
            ).format(
                '\n'.join(
                    [
                        f"{'├' if i < len(options) - 1 else '└'} {x.label}"
                        for i, x in enumerate(options)
                    ]
                )
            )
            # noinspection PyUnresolvedReferences
            self.children[0].disabled = False
        elif not init:
            # noinspection PyUnresolvedReferences
            self.children[0].disabled = True
        else:
            # noinspection PyUnresolvedReferences
            self.children[0].disabled = True
            embed = None
        # noinspection PyUnresolvedReferences
        self.children[2].disabled = not self.dir
        return embed

    async def create_select(self) -> bool:
        _, sub_dirs = await self.node.list_directory(self.directory, is_dir=True, ignore=self.ignore,
                                                     order=SortOrder.NAME)
        select = cast(Select, self.children[0])
        if sub_dirs:
            select.options = [
                SelectOption(label=os.path.basename(x), value=x)
                for x in sub_dirs if os.path.basename(x)
            ][:25]
            return True
        else:
            select.options = [SelectOption(label="None", value="None")]
            return False

    async def refresh(self, interaction: discord.Interaction) -> None:
        embed = await self.render()
        if interaction.message:
            await interaction.message.edit(view=self, embed=embed)
        else:
            await interaction.edit_original_response(view=self, embed=embed)

    @discord.ui.select(min_values=0, max_values=1, placeholder="Pick a directory ...")
    async def on_select(self, interaction: discord.Interaction, select: Select):
        try:
            await interaction.response.defer()
            self.dir = os.path.relpath(select.values[0], self.base_dir)
            await self.refresh(interaction)
        except Exception as ex:
            interaction.client.log.exception(ex)

    @discord.ui.button(label="Upload", style=ButtonStyle.green, row=2)
    async def on_upload(self, interaction: discord.Interaction, _button: Button):
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Up", style=ButtonStyle.secondary)
    async def on_up(self, interaction: discord.Interaction, _button: Button):
        await interaction.response.defer()
        if self.dir:
            self.dir = os.path.dirname(self.dir)
            await self.refresh(interaction)

    @discord.ui.button(label="Create", style=ButtonStyle.primary)
    async def on_create(self, interaction: discord.Interaction, _button: Button):
        class TextModal(Modal, title="Create Directory"):
            name = TextInput(label="Name", max_length=80, required=True)

            async def on_submit(derived, interaction: discord.Interaction) -> None:
                await interaction.response.defer()
                derived.stop()

        modal = TextModal()
        await interaction.response.send_modal(modal)
        if not await modal.wait():
            new_name = re.sub(r'[\\/\.]', '', modal.name.value)
            await self.node.create_directory(os.path.join(self.directory, new_name))
            if self.dir:
                self.dir = os.path.join(self.dir, new_name)
            else:
                self.dir = modal.name.value
            await self.refresh(interaction)

    @discord.ui.button(label="Cancel", style=ButtonStyle.red, row=2)
    async def on_cancel(self, interaction: discord.Interaction, _button: Button):
        await interaction.response.defer()
        self.base_dir = self.dir = None
        self.stop()


class UploadView(DirectoryPicker):

    def __init__(self, node: Node, base_dir: str, ignore: list[str] | None = None):
        super().__init__(node, base_dir, ignore)
        self.overwrite = False

    async def render(self, init=False) -> discord.Embed | None:
        embed = await super().render(init)
        if 'Overwrite' not in cast(Button, self.children[-1]).label:
            button = Button(label="❌ Overwrite")
            button.callback = self.on_overwrite
            self.add_item(button)
        return embed

    async def on_overwrite(self, interaction: discord.Interaction):
        await interaction.response.defer()
        self.overwrite = not self.overwrite
        cast(Button, self.children[-1]).label = '✔️ Overwrite' if self.overwrite else '❌ Overwrite'
        await interaction.edit_original_response(view=self)


class NodeUploadHandler:

    def __init__(self, node: Node, message: discord.Message, patterns: list[str]):
        from services.bot import BotService

        self.node = node
        self.message = message
        self.channel = message.channel
        self.log = node.log
        self.bot = ServiceRegistry.get(BotService).bot
        self.patterns: list[re.Pattern[str] | str] = [
            re.compile(p, flags=re.IGNORECASE) if isinstance(p, str) else p
            for p in patterns
        ]
        self.overwrite = False

    @staticmethod
    def is_valid(
        message: discord.Message,
        patterns: list[str | re.Pattern[str]],   # list of regexes (string or compiled)
        roles: list[int | str]
    ) -> bool:
        """
        Return True if *message* is a user‑sent message that contains at least
        one attachment whose filename matches any of the supplied regular‑
        expressions, and the author has at least one of the required *roles*.

        Parameters
        ----------
        message : discord.Message
            The message to validate.
        patterns : list[str | re.Pattern]
            Regex patterns to match against the attachment filenames.
            Strings are compiled on‑the‑fly with ``re.IGNORECASE``.
        roles : list[int | str]
            Role IDs or names that are allowed to upload.

        Returns
        -------
        bool
            True if the message passes all checks, False otherwise.
        """
        if message.author.bot or not message.attachments:
            return False

        compiled_patterns: list[re.Pattern[str]] = [
            re.compile(p, flags=re.IGNORECASE) if isinstance(p, str) else p
            for p in patterns
        ]

        if not any(
            any(p.search(att.filename) for p in compiled_patterns)
            for att in message.attachments
        ):
            return False

        if not utils.check_roles(roles, message.author):
            return False

        return True

    async def render(self, directory: str, ignore_list: list[str] | None = None) -> str | None:
        # do we have multiple subdirectories to upload to?
        view = UploadView(self.node, directory, ignore=ignore_list)
        embed = await view.render(init=True) or discord.utils.MISSING
        try:
            msg = await self.channel.send(embed=embed, view=view)
        except Exception as ex:
            self.log.exception(ex)
            return None
        try:
            if await view.wait():
                await self.channel.send(_('Upload aborted.'))
                return None
            directory = view.directory
            self.overwrite = view.overwrite
            if not directory:
                await self.channel.send(_('Upload aborted.'))
                return None

            return directory

        finally:
            await msg.delete()

    async def upload_file(self, directory: str, att: discord.Attachment) -> UploadStatus:
        self.log.debug(f"Uploading {att.filename} to {self.node.name}:{directory} ...")
        filename = os.path.join(directory, att.filename)
        if not self.overwrite:
            rc = await self.node.write_file(filename, att.url, overwrite=False)
            if rc == UploadStatus.FILE_EXISTS:
                self.log.debug("File exists, asking for overwrite.")
                ctx = await self.bot.get_context(self.message)
                if not await utils.yn_question(ctx, _('File exists. Do you want to overwrite it?')):
                    await self.channel.send(_('Upload aborted.'))
                    return rc
                rc = await self.node.write_file(filename, att.url, overwrite=True)
        else:
            rc = await self.node.write_file(filename, att.url, overwrite=True)
        if rc != UploadStatus.OK:
            self.log.debug(f"Error while uploading: {rc}")
            await self.channel.send(_('Error while uploading: {}').format(rc.name))
        return rc

    async def handle_attachment(self, directory: str, att: discord.Attachment) -> UploadStatus:
        rc = await self.upload_file(directory, att)
        if rc == UploadStatus.OK:
            await self.channel.send(_("File {} uploaded.").format(utils.escape_string(att.filename)))
            await self.bot.audit(f'uploaded file "{utils.escape_string(att.filename)}"',
                                 node=self.node, user=self.message.author)
        return rc

    async def post_upload(self, uploaded: list[discord.Attachment]):
        ...

    async def upload(self, base_dir: str, ignore_list: list[str] | None = None,
                     attachments: list[discord.Attachment] | None = None):
        directory = await self.render(base_dir, ignore_list)
        if not directory:
            return

        if not attachments:
            attachments = [
                att for att in self.message.attachments
                if any(p.search(att.filename) for p in self.patterns)
            ]

        # run all uploads in parallel
        tasks = [self.handle_attachment(directory, att) for att in attachments]
        ret_vals = await asyncio.gather(*tasks, return_exceptions=True)

        uploaded = []
        for idx, ret in enumerate(ret_vals):
            if isinstance(ret, Exception):
                self.log.error(f"Error during upload of {attachments[idx].filename}: {ret}")
            elif ret == UploadStatus.OK:
                uploaded.append(attachments[idx])

        # handle aftermath
        await self.post_upload(uploaded)


class ServerUploadHandler(NodeUploadHandler):

    def __init__(self, server: Server, message: discord.Message, patterns: list[str]):
        super().__init__(server.node, message, patterns)
        self.server = server

    @staticmethod
    async def get_server(
            message: discord.Message,
            *,
            channel_id: int | None = None,
            filter_func: Callable[[Server], bool] = None
    ) -> Server | list[Server] | None:
        from services.bot import BotService

        bot = ServiceRegistry.get(BotService).bot
        server = bot.get_server(message, admin_only=True)
        if not channel_id:
            channel_id = bot.locals.get('channels', {}).get('admin')

        if not server and ((message.channel.id == channel_id) or isinstance(message.channel, discord.DMChannel)):
            ctx = await bot.get_context(message)
            server = await utils.server_selection(
                bot,
                ctx,
                title=_("To which server do you want to upload?"),
                filter_func=filter_func
            )
            if not server:
                await ctx.send(_('Upload aborted.'))
                return None
        return server


class DatabaseModal(Modal):
    def __init__(
            self,
            node: Node,
            table_name: str,
            columns: list[str],
            title: str = "Data Entry Form"
    ):
        super().__init__(title=title)
        self.node = node
        self.table_name = table_name
        self.columns = columns
        self.column_types = {}
        self.response = {}

    async def get_column_info(self) -> dict[str, dict[str, Any]]:
        """
        Fetch column information from the database schema using async psycopg3.
        Returns a dictionary of column information including type, constraints, etc.
        """
        query = """
                SELECT column_name,
                       data_type,
                       is_nullable,
                       column_default,
                       character_maximum_length,
                       numeric_precision,
                       numeric_scale
                FROM information_schema.columns
                WHERE table_name = %s
                  AND column_name = ANY (%s::text[])
                """

        columns_info = {}
        async with self.node.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                async for row in await cur.execute(query, (self.table_name, self.columns)):
                    columns_info[row['column_name']] = {
                        'data_type': row['data_type'],
                        'is_nullable': row['is_nullable'] == 'YES',
                        'default': row['column_default'],
                        'max_length': row['character_maximum_length'],
                        'numeric_precision': row['numeric_precision'],
                        'numeric_scale': row['numeric_scale']
                    }

        return columns_info

    async def setup_fields(self):
        """
        Set up TextInput fields based on column information
        """
        columns_info = await self.get_column_info()

        for column_name in self.columns:
            info = columns_info[column_name]

            # Store column type for validation
            self.column_types[column_name] = info['data_type']

            # Configure TextInput based on data type
            field_params: dict[str, Any] = {
                'label': column_name.replace('_', ' ').title(),
                'required': not info['is_nullable'],
                'placeholder': f"Enter {column_name.replace('_', ' ')}..."
            }

            # Add max_length for text fields
            if info['max_length']:
                field_params['max_length'] = min(info['max_length'], 4000)  # Discord's limit

            # Configure field based on data type
            if info['data_type'] in ('integer', 'bigint', 'smallint'):
                field_params['placeholder'] = 'Enter a number...'
                field_params['max_length'] = 20
            elif info['data_type'] in ('timestamp', 'timestamp without time zone'):
                field_params['placeholder'] = 'YYYY-MM-DD HH:MM'
            elif info['data_type'] in ('numeric', 'decimal'):
                field_params['placeholder'] = f'Enter a decimal number...'
                if info['numeric_precision']:
                    max_digits = info['numeric_precision']
                    if info['numeric_scale']:
                        field_params['placeholder'] += f' (max {info["numeric_scale"]} decimal places)'
                    field_params['max_length'] = max_digits + 1  # +1 for decimal point

            # Create and add the TextInput field
            text_input = TextInput(**field_params)
            self.add_item(text_input)
            setattr(self, column_name, text_input)

    @staticmethod
    def validate_integer(value: str) -> int:
        """Validate and convert integer input"""
        try:
            return int(value)
        except ValueError:
            raise ValueError(f"'{value}' is not a valid integer")

    @staticmethod
    def validate_numeric(value: str, scale: int = None) -> float:
        """Validate and convert numeric input"""
        try:
            num = float(value)
            if scale is not None:
                decimal_str = str(num).split('.')
                if len(decimal_str) > 1 and len(decimal_str[1]) > scale:
                    raise ValueError(f"Number can't have more than {scale} decimal places")
            return num
        except ValueError as e:
            raise ValueError(f"'{value}' is not a valid number: {str(e)}")

    @staticmethod
    def validate_timestamp(value: str) -> datetime:
        """Validate and convert timestamp input"""
        try:
            return datetime.strptime(value, '%Y-%m-%d %H:%M')
        except ValueError:
            raise ValueError("Invalid date format. Use YYYY-MM-DD HH:MM")

    async def on_submit(self, interaction: discord.Interaction):
        # Validate and convert all inputs
        validated_data = {}
        columns_info = await self.get_column_info()

        for column_name, column_info in columns_info.items():
            value = getattr(self, column_name).value

            # Skip empty optional fields
            if not value and not getattr(self, column_name).required:
                continue

            # Validate based on column type
            if column_info['data_type'] in ('integer', 'bigint', 'smallint'):
                validated_data[column_name] = self.validate_integer(value)
            elif column_info['data_type'] in ('numeric', 'decimal'):
                validated_data[column_name] = self.validate_numeric(
                    value,
                    scale=column_info['numeric_scale']
                )
            elif column_info['data_type'] in ('timestamp', 'timestamp without time zone'):
                validated_data[column_name] = self.validate_timestamp(value)
            else:  # text, varchar, etc.
                validated_data[column_name] = value

        # Generate INSERT query
        columns = ', '.join(validated_data.keys())
        placeholders = ', '.join(['%s'] * len(validated_data))
        query = f"""
            INSERT INTO {self.table_name} ({columns})
            VALUES ({placeholders})
            RETURNING *
        """

        # Execute query
        async with self.node.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(query, list(validated_data.values()))
                self.response = await cur.fetchone()

        await interaction.response.send_message(
            f"Data successfully inserted into {self.table_name}!",
            ephemeral=True
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        """Handle any errors that occur during modal submission"""
        if isinstance(error, ValueError):
            # Handle validation errors
            await interaction.response.send_message(
                f"Validation error: {str(error)}",
                ephemeral=True
            )
        else:
            # Handle other errors
            await interaction.response.send_message(
                f"An error occurred: {str(error)}",
                ephemeral=True
            )
            logger.error(f"Error while inserting a new row in {self.table_name}: {error}")
