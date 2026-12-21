"""GameMaster's upload listener must leave Foothold Config .lua files to the Foothold plugin.

A message carrying ``Foothold Config.lua`` is handled by Foothold's Config uploader (destination
``Missions/Saves/``). The GameMaster listener matches any ``.lua`` attachment and used to copy the
same file into ``Missions/Scripts/`` as well. Pinned here: the Foothold Config attachment is never
uploaded nor audited by GameMaster (a Foothold-Config-only message is left untouched), while an
ordinary ``myscript.lua`` in the same message is still uploaded.
"""

from __future__ import annotations

import asyncio
import logging
import os
import types

import discord
import pytest

from core import UploadStatus
from core.services.registry import ServiceRegistry
from core.utils.discord import NodeUploadHandler
from plugins.gamemaster import commands as gamemaster_commands
from plugins.gamemaster.commands import GameMaster, is_foothold_config
from plugins.gamemaster.upload import GameMasterUploadHandler


class _Role:
    def __init__(self, name, role_id=1):
        self.name = name
        self.id = role_id


class _Member(discord.Member):
    """Real discord.Member subclass: the role gate uses isinstance(member, discord.Member)."""

    def __init__(self, roles=("DCS Admin",), member_id=1234, bot=False):
        self._fake_id = member_id
        self._fake_roles = [_Role(name, idx + 1) for idx, name in enumerate(roles)]
        self._fake_bot = bot
        self._fake_name = "tester"

    @property
    def id(self):
        return self._fake_id

    @property
    def roles(self):
        return self._fake_roles

    @property
    def bot(self):
        return self._fake_bot

    @property
    def display_name(self):
        return self._fake_name

    @property
    def name(self):
        return self._fake_name

    @property
    def mention(self):
        return f"<@{self._fake_id}>"


class _Attachment:
    def __init__(self, filename):
        self.filename = filename
        self.url = "https://example.invalid/" + filename


class _Channel:
    def __init__(self, channel_id=1000):
        self.id = channel_id
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)


class _Message:
    def __init__(self, author, channel, attachments=()):
        self.author = author
        self.channel = channel
        self.attachments = list(attachments)
        self.content = ""
        self.deleted = False

    async def delete(self):
        self.deleted = True


class _Node:
    def __init__(self):
        self.log = logging.getLogger("gamemaster.tests")
        self.name = "dcs-01"
        self.proxy = None
        self.proxy_auth = None
        self.writes = []

    async def write_file(self, target, source, overwrite=False):
        self.writes.append((target, source, overwrite))
        return UploadStatus.OK


class _Instance:
    name = "DCS_Server"


class _Server:
    def __init__(self, tmp_path, node=None, display="Alpha"):
        self.node = node or _Node()
        self.name = display
        self.display_name = display
        self.instance = _Instance()
        self._missions = str(tmp_path / "Missions")

    async def get_missions_dir(self):
        return self._missions


class _Bot:
    def __init__(self, member=None):
        self.servers = {}
        self.roles = {"DCS Admin": ["DCS Admin"]}
        self.audits = []
        self._member = member

    async def get_member(self, member_id):
        return self._member

    async def audit(self, message, *, user=None, server=None, node=None, **kwargs):
        self.audits.append(message)


def _cog(bot, uploads):
    cog = object.__new__(GameMaster)
    cog.bot = bot
    cog.log = logging.getLogger("gamemaster.tests")
    cog.get_config = lambda server=None, **kwargs: {"uploads": uploads}
    return cog


def _run(cog, message):
    asyncio.run(cog.on_message(message))


def _setup(monkeypatch, tmp_path, filenames=("myscript.lua",), author=None):
    server = _Server(tmp_path)
    bot = _Bot(member=_Member())
    scripts_dir = str(tmp_path / "Scripts")
    uploads = {"discord": ["DCS Admin"], "script_dir": scripts_dir}
    channel = _Channel()
    message = _Message(_Member() if author is None else author, channel,
                       [_Attachment(name) for name in filenames])
    served = []
    post_uploads = []

    async def fake_get_server(msg, **kwargs):
        served.append(msg)
        return server

    monkeypatch.setattr(GameMasterUploadHandler, "get_server", staticmethod(fake_get_server))

    async def fake_render(self, directory, ignore_list=None):
        return directory

    monkeypatch.setattr(NodeUploadHandler, "render", fake_render)

    async def fake_post_upload(self, uploaded):
        post_uploads.append([att.filename for att in uploaded])

    monkeypatch.setattr(GameMasterUploadHandler, "post_upload", fake_post_upload)

    monkeypatch.setattr(
        ServiceRegistry, "get",
        classmethod(lambda cls, service: types.SimpleNamespace(bot=bot))
    )

    cog = _cog(bot, uploads)
    return cog, message, server, channel, bot, scripts_dir, served, post_uploads


def test_foothold_config_is_not_uploaded_to_scripts(monkeypatch, tmp_path):
    """A Foothold Config attachment in a mixed message is left to Foothold; the script still goes up."""
    cog, message, server, channel, bot, scripts_dir, _, post_uploads = _setup(
        monkeypatch, tmp_path, filenames=("Foothold Config.lua", "myscript.lua"))

    _run(cog, message)

    targets = [target for target, _, _ in server.node.writes]
    assert targets == [os.path.join(scripts_dir, "myscript.lua")]
    assert not any("Foothold Config" in target for target in targets)
    assert post_uploads == [["myscript.lua"]]
    assert not any("Foothold Config" in audit for audit in bot.audits)
    assert not any(sent and "Foothold Config" in str(sent) for sent in channel.sent)
    assert message.deleted is True


def test_foothold_config_only_message_is_left_alone(monkeypatch, tmp_path):
    """A Foothold-Config-only message is unreferenced: no upload, no audit, no message delete."""
    cog, message, server, channel, bot, _, served, post_uploads = _setup(
        monkeypatch, tmp_path, filenames=("Foothold Config.lua",))

    _run(cog, message)

    assert server.node.writes == []
    assert post_uploads == []
    assert served == []
    assert bot.audits == []
    assert channel.sent == []
    assert message.deleted is False


def test_foothold_config_name_variants_are_skipped(monkeypatch, tmp_path):
    """Every name the Foothold uploader accepts is skipped by GameMaster."""
    names = ("foothold_config_v4.lua", "Foothold-Config-4.5.lua", "FOOTHOLD CONFIG WW2.lua")
    cog, message, server, channel, bot, _, served, _ = _setup(
        monkeypatch, tmp_path, filenames=names)

    _run(cog, message)

    assert server.node.writes == []
    assert served == [] and message.deleted is False


@pytest.mark.parametrize(("filename", "expected"), [
    ("Foothold Config.lua", True),
    ("Foothold Config WW2.lua", True),
    ("foothold_config_v4.lua", True),
    ("Foothold-Config-4.5.lua", True),
    ("FOOTHOLD CONFIG.LUA", True),
    ("myscript.lua", False),
    ("Foothold Script.lua", False),
    ("Foothold Config.json", False),
    ("Foothold Config.lua.bak", False),
])
def test_foothold_config_filename_detection(filename, expected):
    assert is_foothold_config(filename) is expected


def test_foothold_config_pattern_is_case_insensitive():
    assert gamemaster_commands.FOOTHOLD_CONFIG_PATTERN.pattern == r'^foothold[ _-]*config.*\.lua$'
