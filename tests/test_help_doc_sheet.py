"""The /doc sheet and the /help pages: a command that is a METHOD of a Group still has a plugin.

A command declared on a plain ``app_commands.Group`` binds to that GROUP, and ``__cog_name__``
exists only on a Cog — reading it raises and takes the whole listing down with it. The pins here
drive the SHIPPED functions over a real ``discord.py`` tree holding both shapes.
"""
from __future__ import annotations

import asyncio
import logging
import types

import discord
import pytest
from discord.ext import commands

import plugins.help.commands as help_commands
from core import Group, command

#: A fake plugin module. Its ``__module__`` is what names the plugin folder, so the classes have to
#: live under ``plugins.admin`` — the same module path a real plugin's commands module has.
FAKE_MODULE = "plugins.admin.probe_help_group"

SOURCE = '''
import discord

from core import Group, command


class UserAdmin(Group):
    @command(name="add", description="add an account")
    async def add(self, interaction: discord.Interaction):
        """x"""


class WebAdmin(Group):
    @command(name="status", description="show the website gates")
    async def status(self, interaction: discord.Interaction):
        """x"""


user_group = UserAdmin(name="user", description="local accounts")
webadmin_group = WebAdmin(name="webadmin", description="admin website")
webadmin_group.add_command(user_group)


class Admin(commands.Cog):
    webadmin = webadmin_group

    @command(name="plain", description="a cog command")
    async def plain(self, interaction: discord.Interaction):
        """x"""


class GreenieBoard(commands.Cog):
    @command(name="greenie", description="a board command")
    async def greenie(self, interaction: discord.Interaction):
        """x"""
'''


@pytest.fixture
def tree():
    """A real command tree: a cog command, a group command, a nested-group command, and a cog whose
    name is NOT its folder capitalised (``GreenieBoard`` in ``plugins/greenieboard``)."""
    module = types.ModuleType(FAKE_MODULE)
    module.__dict__["commands"] = commands
    exec(compile(SOURCE, "plugins/admin/probe_help_group.py", "exec"), module.__dict__)
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())

    async def _build():
        await bot.add_cog(module.Admin(bot))
        await bot.add_cog(module.GreenieBoard(bot))
        # a bound command carries its slash mention; with no BotService these are never bound
        for cmd in bot.tree.walk_commands():
            if isinstance(cmd, Group):
                continue
            cmd.mention = "/" + cmd.qualified_name

    async def fake_context(interaction):
        return types.SimpleNamespace(bot=bot, guild=None, command=None, prefix="!")

    asyncio.run(_build())
    bot.get_context = fake_context
    interaction = types.SimpleNamespace(client=bot, guild=None)
    return types.SimpleNamespace(bot=bot, module=module, interaction=interaction)


def test_a_group_bound_command_names_its_plugin(tree):
    """``__cog_name__`` is a Cog's, so the module decides — and the cog list spells it properly."""
    by_name = {cmd.qualified_name: cmd
               for cmd in tree.bot.tree.walk_commands() if not isinstance(cmd, Group)}
    assert help_commands.plugin_name(by_name["plain"], tree.bot) == "Admin"
    assert help_commands.plugin_name(by_name["webadmin status"], tree.bot) == "Admin"
    # the NESTED group is the binding of its own commands, so one parent step would answer "user"
    assert help_commands.plugin_name(by_name["webadmin user add"], tree.bot) == "Admin"
    # folder ``greenieboard``, cog ``GreenieBoard``: the folder must not be capitalised into a lie
    assert help_commands.plugin_name(by_name["greenie"], tree.bot) == "GreenieBoard"


def test_the_doc_sheet_answers_instead_of_raising(tree):
    """The whole xlsx died on one group-bound command; every row must now carry its plugin."""
    sheet = asyncio.run(help_commands.Help.discord_commands_to_df(
        types.SimpleNamespace(log=logging.getLogger("test")), tree.interaction))
    plugins = dict(zip(sheet["Command"], sheet["Plugin"]))
    assert plugins["/webadmin status"] == "Admin"
    assert plugins["/webadmin user add"] == "Admin"
    assert plugins["/plain"] == "Admin"
    assert plugins["/greenie"] == "GreenieBoard"


def test_the_help_page_lists_the_group_commands(tree):
    """/help's per-plugin page kept a command by its MODULE, so a group's commands were invisible."""
    help_self = types.SimpleNamespace(bot=types.SimpleNamespace(
        locals={"command_prefix": "."}, user=types.SimpleNamespace(display_name="Bot")))
    embed = asyncio.run(help_commands.Help.HelpView.print_commands(
        help_self, tree.interaction, plugin="Admin"))
    listed = " ".join(field.value for field in embed.fields)
    assert "/webadmin status" in listed
    assert "/webadmin user add" in listed
    assert "/plain" in listed
    assert "/greenie" not in listed, "another plugin's command leaked onto this page"


def test_the_old_expression_is_what_raised(tree):
    """The ratchet: the attribute the fix removed must still be absent from a group binding.

    Pinned so a future 'simplification' back to ``cmd.binding.__cog_name__`` fails HERE rather than
    on the owner's first /doc after a release.
    """
    status = next(cmd for cmd in tree.bot.tree.walk_commands()
                  if cmd.qualified_name == "webadmin status")
    with pytest.raises(AttributeError):
        status.binding.__cog_name__
    assert not hasattr(discord.app_commands.Group, "__cog_name__")
