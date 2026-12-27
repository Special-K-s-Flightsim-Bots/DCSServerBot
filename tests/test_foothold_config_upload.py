"""Offline tests for the Foothold Config Discord upload listener (no live Discord/node)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import types

import discord
import pytest

from core import ServerUploadHandler
from core.services.registry import ServiceRegistry
from plugins.foothold import commands as foothold_commands
from plugins.foothold import configimport, missions
from plugins.foothold import upload as foothold_upload
from plugins.foothold import webui as foothold_page
from plugins.foothold.upload import FootholdConfigUploadHandler
from test_foothold_missions import FakeNode, FakeServer

NORMAL = """\
-- Foothold release: v6.7.2
-- Foothold mission version: v6.7.2
-- Foothold map: Afghanistan

-- ============================================================================
-- Mission options
-- ============================================================================

Era = "Modern"
FootholdLocale = "EN"
-- @gui label="PvP"
PvP = true
CustomScalar = "default"

-- ============================================================================
-- Ground Units
-- ============================================================================

-- @gui label="Templates" editor="checkboxTable"
Templates = {
    ["Always"] = true, -- eras = Coldwar|Modern;
    ["Vietnam only"] = false, -- eras = Vietnam;
    ["Fresh"] = true,
}
-- @gui editor="bucket" installPolicy="keepTable"
allowedPlanesBlue = {
    "F-5E",
    -- "MiG-21",
}
NewSetting = "x"
"""

NORMAL_OLD = (NORMAL.replace('PvP = true', 'PvP = false')
              .replace('CustomScalar = "default"', 'CustomScalar = "mine"')
              .replace('    ["Fresh"] = true,\n', '')
              .replace('allowedPlanesBlue = {\n    "F-5E",\n    -- "MiG-21",\n}',
                       'allowedPlanesBlue = {\n    "F-5E",\n    "MiG-21",\n    "A-10C",\n}')
              .replace('NewSetting = "x"\n', ''))

WW2 = """\
-- Foothold release: v6.7.2

-- ============================================================================
-- Mission options
-- ============================================================================

AllowedWW2Planes = {
    "P-51D",
}
FootholdLocale = "EN"
"""

_UNSET = object()

_CURRENT_BOT = [None]


class _RegistryBot:
    """ServiceRegistry.get(BotService).bot handed to the upload handler base class."""

    @property
    def bot(self):
        return _CURRENT_BOT[0]


@pytest.fixture(autouse=True)
def _registry_bot(monkeypatch):
    monkeypatch.setattr(ServiceRegistry, "get",
                        classmethod(lambda cls, service: _RegistryBot()))
    yield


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
        self.sent = []                  # every call to message.author.send(...)

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return None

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


class _NonMember:
    def __init__(self, member_id=55):
        self.id = member_id
        self.bot = False
        self.display_name = "outsider"
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append((content, kwargs))
        return None


class _PromptMessage:
    """A message the bot posted, editable and deletable like a discord.Message."""

    def __init__(self, channel, content=None, view=None, ephemeral=False, embed=None):
        self.channel = channel
        self.content = content
        self.view = view
        self.embed = embed
        self.ephemeral = ephemeral
        self.edits = []
        self.deleted = False

    async def edit(self, content=_UNSET, view=_UNSET, embed=_UNSET, **kwargs):
        if content is not _UNSET:
            self.content = content
        if view is not _UNSET:
            self.view = view
        if embed is not _UNSET:
            self.embed = embed
        self.edits.append({"content": content, "view": view, "embed": embed})
        return self

    async def delete(self):
        self.deleted = True


class _Channel:
    """Public channel: send() records public messages only."""

    def __init__(self, channel_id=1000):
        self.id = channel_id
        self.sent = []
        self.messages = []

    async def send(self, content=None, embed=None, **kwargs):
        self.sent.append(content)
        message = _PromptMessage(self, content, kwargs.get("view"), embed=embed)
        self.messages.append(message)
        return message


class _Attachment:
    def __init__(self, filename, data=b"", size=None):
        self.filename = filename
        self.data = data
        self.size = len(data) if size is None else size
        self.url = "https://example.invalid/" + filename


class _Message:
    def __init__(self, author, channel, attachments=(), delete_error=None):
        self.author = author
        self.channel = channel
        self.attachments = list(attachments)
        self.deleted = False
        self._delete_error = delete_error

    async def reply(self, content=None, **kwargs):
        return await self.channel.send(content, **kwargs)

    async def delete(self):
        if self._delete_error:
            raise self._delete_error
        self.deleted = True


class _Followup:
    def __init__(self, interaction):
        self.interaction = interaction
        self.sent = []
        self.messages = []

    async def send(self, content=None, *, view=None, ephemeral=False, wait=False,
                   embed=None, **kwargs):
        self.sent.append({"content": content, "ephemeral": ephemeral, "wait": wait})
        if not wait:
            return None
        message = _PromptMessage(self.interaction.channel, content, view,
                                 ephemeral=ephemeral, embed=embed)
        self.messages.append(message)
        self.interaction.ephemeral_messages.append(message)
        return message


class _Interaction:
    """Component interaction: response.defer / send_message / edit_message / edit_original_response."""

    def __init__(self, user, message):
        self.user = user
        self.message = message
        self.channel = message.channel
        self.deferred = False
        self.defer_kwargs = {}
        self.responses = []                 # (content, ephemeral) from response.send_message
        self.edits = []
        self.ephemeral_messages = []        # thinking placeholder, previews, followups
        self.followup = _Followup(self)
        self._original = None

    @property
    def response(self):
        return self

    async def defer(self, **kwargs):
        self.deferred = True
        self.defer_kwargs = kwargs

    async def send_message(self, content=None, *, ephemeral=False, view=None, embed=None,
                           **kwargs):
        self.responses.append((content, ephemeral))
        message = _PromptMessage(self.channel, content, view, ephemeral=ephemeral, embed=embed)
        self.ephemeral_messages.append(message)
        return message

    async def edit_message(self, content=_UNSET, view=_UNSET, embed=_UNSET, **kwargs):
        await self.message.edit(content=content, view=view, embed=embed)
        self.edits.append({"content": content, "view": view, "embed": embed})

    async def edit_original_response(self, content=_UNSET, view=_UNSET, embed=_UNSET, **kwargs):
        await self.message.edit(content=content, view=view, embed=embed)
        self.edits.append({"content": content, "view": view, "embed": embed})

    async def original_response(self):
        if self._original is None:
            self._original = _PromptMessage(self.channel, None, None, ephemeral=True)
            self.ephemeral_messages.append(self._original)
        return self._original


class _Bot:
    def __init__(self, servers=(), member=None):
        self.servers = {server.name: server for server in servers}
        self.roles = {"DCS Admin": ["DCS Admin"]}
        self.audits = []
        self._member = member
        self.get_member_calls = 0

    async def get_member(self, member_id):
        self.get_member_calls += 1
        return self._member

    async def audit(self, message, *, user=None, server=None, node=None, **kwargs):
        self.audits.append({"message": message, "user": user, "server": server})


class _Plugin:
    def __init__(self, locals_=None, configs=None):
        self.locals = locals_ or {}
        self._configs = configs or {}
        self.log = logging.getLogger("foothold.tests")
        self.node = types.SimpleNamespace(proxy=None, proxy_auth=None)

    def get_config(self, server):
        return self._configs.get(server.instance.name, self._configs.get("DEFAULT", {}))


class _FailingNode(FakeNode):
    """Refuse the Config target write while reads still work."""

    async def write_file(self, target, source, overwrite=False):
        normalized = target.replace("\\", "/")
        if normalized.endswith("/Foothold Config.lua") or normalized.endswith("/Foothold Config WW2.lua"):
            from test_foothold_missions import _Status
            return _Status.WRITE_ERROR
        return await super().write_file(target, source, overwrite=overwrite)


def _server(tmp_path, node=None, name="DCS_Server", display="Alpha"):
    node = node or FakeNode(name="dcs-01")
    if not hasattr(node, "log"):
        node.log = logging.getLogger("foothold.tests")
    if not hasattr(node, "proxy"):
        node.proxy = None
        node.proxy_auth = None
    server = FakeServer(str(tmp_path / "Missions"), node, name=display)
    server.display_name = display
    server.instance.name = name
    server.node = node
    return server


def _cog(bot, plugin):
    _CURRENT_BOT[0] = bot
    return foothold_commands.FootholdConfigUpload(bot, plugin)


def _patch_download(monkeypatch, contents):
    calls = []

    async def fake_download(att, node):
        calls.append(att.filename)
        return contents[att.filename]

    monkeypatch.setattr(foothold_upload, "download_attachment", fake_download)
    return calls


def _patch_get_server(monkeypatch, result):
    calls = []

    async def fake_get_server(message, **kwargs):
        calls.append(kwargs)
        return result

    monkeypatch.setattr(foothold_commands.ServerUploadHandler, "get_server",
                        staticmethod(fake_get_server))
    return calls


def _saves_path(server, filename="Foothold Config.lua"):
    return missions._join(server.instance.home, "Missions", missions.SAVES_SUBDIR, filename)


def _run(cog, message):
    asyncio.run(cog.on_message(message))


def _press(target, button, user=None, view=None):
    """Invoke a view button like discord.py: interaction_check first, then the callback."""
    view = view or target.view
    if user is None:
        user = _Member(member_id=view.user_id)
    interaction = _Interaction(user, target)
    if not asyncio.run(view.interaction_check(interaction)):
        return interaction
    item = next(child for child in view.children if child.label.casefold() == button.casefold())
    asyncio.run(item.callback(interaction))
    return interaction


def _setup(monkeypatch, tmp_path, data=b"", filename="Foothold Config.lua", *,
           role=("DCS Admin",), uploads=None, plugin_locals=None, node=None, server=None,
           author=None, attachments=None, delete_error=None, get_server=None):
    server = server or _server(tmp_path, node)
    bot = _Bot([server], member=author if author is not None else _Member(role))
    config = {"DEFAULT": {"uploads": uploads if uploads is not None else {"discord": ["DCS Admin"]}}}
    plugin = _Plugin(plugin_locals or {}, config)
    channel = _Channel()
    atts = attachments if attachments is not None else [
        _Attachment(filename, data)]
    contents = {att.filename: att.data for att in atts}
    downloads = _patch_download(monkeypatch, contents)
    calls = _patch_get_server(monkeypatch, server if get_server is None else get_server)
    message = _Message(_Member(role) if author is None else author, channel, atts,
                       delete_error=delete_error)
    return _cog(bot, plugin), message, server, bot, channel, calls, downloads


def _review(cog, message, channel, user=None):
    """Run on_message and press the public Review button; returns (prompt, interaction)."""
    _run(cog, message)
    prompt = channel.messages[-1]
    interaction = _press(prompt, foothold_upload.REVIEW_LABEL, user=user)
    return prompt, interaction


def _preview(interaction, index=0):
    """The ephemeral preview message produced by a review press."""
    return interaction.ephemeral_messages[index]


def _apply(preview, user=None):
    return _press(preview, "apply", user=user)


def _cancel(preview, user=None):
    return _press(preview, "cancel", user=user)


def _embed_fields(embed) -> dict[str, str]:
    return {field.name: field.value for field in embed.fields}


def _preview_embed_fields(interaction, index=0) -> dict[str, str]:
    return _embed_fields(_preview(interaction, index).embed)


# --------------------------------------------------------------- two-step upload flow

def test_upload_posts_only_public_review_prompt(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, calls, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)

    _run(cog, message)

    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]
    assert len(channel.messages) == 1
    prompt = channel.messages[0]
    assert prompt.content == foothold_upload.PROMPT_SENTENCE
    assert "**Update Foothold Config**" not in prompt.content
    assert "v6.7.2" not in prompt.content and "Normal" not in prompt.content
    assert "PvP" not in prompt.content and "Alpha" not in prompt.content
    view = prompt.view
    assert isinstance(view, foothold_upload.FootholdReviewView)
    assert view.timeout == 300
    assert [item.label for item in view.children] == [
        foothold_upload.REVIEW_LABEL, foothold_upload.CANCEL_LABEL]
    assert [item.style for item in view.children] == [
        discord.ButtonStyle.primary, discord.ButtonStyle.secondary]
    assert message.deleted is False                  # kept until click or timeout
    assert downloads == [] and node.writes == []     # nothing downloaded or written
    assert node.files[_saves_path(server)] == NORMAL_OLD.encode()
    assert bot.audits == []
    assert message.author.sent == []                 # no DM
    assert calls == [{}]


def test_prompt_contains_no_config_values_or_preview(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]
    for forbidden in (
        "**Update Foothold Config**", "Foothold Config.lua", "Normal", "v6.7.2",
        "changed value", "new setting", "Apply", "Alpha",
    ):
        assert forbidden not in prompt.content


def test_prompt_wording_says_about_to_be_uploaded():
    assert "about to be uploaded" in foothold_upload.PROMPT_SENTENCE
    assert "was uploaded" not in foothold_upload.PROMPT_SENTENCE
    assert "nothing is written" in foothold_upload.PROMPT_SENTENCE
    assert "**Review uploaded Foothold Config**" in foothold_upload.PROMPT_SENTENCE
    assert "**Cancel**" in foothold_upload.PROMPT_SENTENCE


def test_prompt_view_has_review_and_cancel_buttons(monkeypatch, tmp_path):
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode())
    _run(cog, message)
    view = channel.messages[0].view
    assert [item.label for item in view.children] == [
        foothold_upload.REVIEW_LABEL, foothold_upload.CANCEL_LABEL]


def test_uploader_press_posts_ephemeral_preview_and_deletes_public(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)

    prompt, interaction = _review(cog, message, channel)

    assert interaction.deferred is True
    assert interaction.defer_kwargs == {"thinking": True, "ephemeral": True}
    [preview] = interaction.ephemeral_messages
    assert preview.ephemeral is True
    assert preview.content is None
    embed = preview.embed
    assert isinstance(embed, discord.Embed)
    assert embed.title == foothold_upload.EMBED_TITLE
    assert embed.title == "Foothold Config upload"
    fields = _embed_fields(embed)
    assert fields["Server"] == "Alpha"
    assert fields["Config"] == "Foothold Config.lua (Normal)"
    assert fields["Release"] == "v6.7.2"
    changed = fields["Changed values (3)"]
    assert "• **PvP** (`PvP`): `false` -> `true`" in changed
    assert "• **Custom Scalar** (`CustomScalar`): `mine` -> `default`" in changed
    assert ("• **Allowed Planes Blue** (`allowedPlanesBlue`): "
            "`[F-5E, MiG-21, A-10C]` -> `[F-5E]`") in changed
    new = fields["New settings (2)"]
    assert "• **Templates** (`Templates`) = `Fresh=true`" in new
    assert "• **New Setting** (`NewSetting`) = `x`" in new
    assert embed.footer.text == "Nothing is written until you press Apply."
    assert "Foothold Config Foothold Config.lua" not in embed.to_dict().__repr__()
    view = preview.view
    assert isinstance(view, foothold_upload.FootholdConfigView)
    assert view.timeout == 120
    assert {item.label: item.style for item in view.children} == {
        "Apply": discord.ButtonStyle.success,
        "Cancel": discord.ButtonStyle.secondary,
    }
    assert view.message is preview
    assert prompt.deleted is True and message.deleted is True
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]   # no extra public text
    assert downloads == ["Foothold Config.lua"]
    assert node.writes == [] and bot.audits == []
    assert message.author.sent == []


def test_review_prompt_timeout_deletes_both_without_write(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]

    asyncio.run(prompt.view.on_timeout())

    assert prompt.deleted is True and message.deleted is True
    assert node.writes == [] and bot.audits == []
    assert downloads == []
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]
    assert message.author.sent == []


def test_prompt_cancel_deletes_both_and_sends_ephemeral_cancelled(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]

    interaction = _press(prompt, foothold_upload.CANCEL_LABEL)

    assert interaction.responses == [(foothold_upload.CANCELLED_SENTENCE, True)]
    assert interaction.deferred is False
    assert interaction.ephemeral_messages[0].ephemeral is True
    assert len(interaction.ephemeral_messages) == 1
    assert prompt.deleted is True and message.deleted is True
    assert downloads == [] and node.writes == []
    assert node.files[target] == NORMAL_OLD.encode()
    assert bot.audits == []
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]
    assert message.author.sent == []


def test_non_uploader_prompt_cancel_is_refused_and_deletes_nothing(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]

    interaction = _press(prompt, foothold_upload.CANCEL_LABEL, user=_Member(member_id=999))

    assert interaction.responses == [(foothold_upload.NOT_UPLOADER_SENTENCE, True)]
    assert prompt.deleted is False and message.deleted is False
    assert prompt.view is not None
    assert downloads == [] and node.writes == [] and bot.audits == []
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]


def test_prompt_cancel_double_press_and_review_after_cancel_refused(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]
    view = prompt.view

    first = _press(prompt, foothold_upload.CANCEL_LABEL, view=view)
    second = _press(prompt, foothold_upload.CANCEL_LABEL, view=view)
    review = _press(prompt, foothold_upload.REVIEW_LABEL, view=view)

    assert first.responses == [(foothold_upload.CANCELLED_SENTENCE, True)]
    assert second.responses == [(foothold_upload.HANDLED_SENTENCE, True)]
    assert review.responses == [(foothold_upload.HANDLED_SENTENCE, True)]
    assert len(review.ephemeral_messages) == 1
    assert downloads == [] and node.writes == [] and bot.audits == []
    assert prompt.deleted is True and message.deleted is True


def test_prompt_cancel_after_review_press_is_refused(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]
    view = prompt.view

    first = _press(prompt, foothold_upload.REVIEW_LABEL, view=view)
    second = _press(prompt, foothold_upload.CANCEL_LABEL, view=view)

    assert first.deferred is True
    assert len(first.ephemeral_messages) == 1
    assert second.responses == [(foothold_upload.HANDLED_SENTENCE, True)]
    assert len(second.ephemeral_messages) == 1
    assert prompt.deleted is True and message.deleted is True


def test_non_uploader_prompt_press_is_refused_ephemerally(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]

    interaction = _press(prompt, foothold_upload.REVIEW_LABEL, user=_Member(member_id=999))

    assert interaction.responses == [(foothold_upload.NOT_UPLOADER_SENTENCE, True)]
    assert interaction.ephemeral_messages[0].ephemeral is True
    assert prompt.deleted is False and message.deleted is False
    assert downloads == [] and node.writes == []
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]
    assert prompt.content == foothold_upload.PROMPT_SENTENCE
    assert prompt.view is not None


def test_review_double_press_is_refused_ephemerally(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]
    view = prompt.view
    first = _press(prompt, foothold_upload.REVIEW_LABEL, view=view)
    second = _press(prompt, foothold_upload.REVIEW_LABEL, view=view)
    assert first.deferred is True
    assert second.responses == [(foothold_upload.HANDLED_SENTENCE, True)]
    assert len(first.ephemeral_messages) == 1
    assert len(second.ephemeral_messages) == 1


def test_validation_error_is_ephemeral_and_deletes_public(monkeypatch, tmp_path):
    broken = NORMAL + "if true then\n"
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, broken.encode())

    prompt, interaction = _review(cog, message, channel)

    [issue] = interaction.ephemeral_messages
    assert issue.ephemeral is True
    assert "Could not upload Foothold Config.lua" in issue.content
    assert issue.view is None
    assert prompt.deleted is True and message.deleted is True
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]
    assert server.node.files == {} and server.node.writes == []
    assert message.author.sent == []


def test_unchanged_config_is_ephemeral_and_deletes_public(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)

    prompt, interaction = _review(cog, message, channel)

    [notice] = interaction.ephemeral_messages
    assert notice.content == "Foothold Config.lua for Alpha is unchanged."
    assert notice.ephemeral is True and notice.view is None
    assert prompt.deleted is True and message.deleted is True
    assert node.writes == [] and channel.sent == [foothold_upload.PROMPT_SENTENCE]
    assert message.author.sent == []


def test_oversize_attachment_is_rejected_ephemerally_before_download(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    att = _Attachment("Foothold Config.lua", b"", size=512 * 1024 + 1)
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({}, {"DEFAULT": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel()
    author = _Member()
    downloads = _patch_download(monkeypatch, {att.filename: NORMAL.encode()})
    _patch_get_server(monkeypatch, server)
    message = _Message(author, channel, [att])
    cog = _cog(bot, plugin)

    prompt, interaction = _review(cog, message, channel)

    [issue] = interaction.ephemeral_messages
    assert "512 KB" in issue.content and issue.view is None
    assert downloads == [] and node.files == {}
    assert prompt.deleted is True and message.deleted is True
    assert author.sent == []


def test_no_dm_send_anywhere_in_success_flow(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    prompt = channel.messages[0]
    interaction = _press(prompt, foothold_upload.REVIEW_LABEL)
    preview = interaction.ephemeral_messages[0]
    apply_interaction = _apply(preview)
    assert apply_interaction.deferred is True
    assert message.author.sent == []
    assert server.node.writes.count(_saves_path(server)) == 1


def test_no_dm_send_anywhere_in_error_flow(monkeypatch, tmp_path):
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, b"not lua")
    _run(cog, message)
    prompt = channel.messages[0]
    _press(prompt, foothold_upload.REVIEW_LABEL)
    assert message.author.sent == []


# --------------------------------------------------------------- gating / detection

def test_allowed_role_uploads_normal_config(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, calls, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    _run(cog, message)
    assert node.files[_saves_path(server)] == NORMAL_OLD.encode()       # no write before Apply
    assert message.deleted is False
    assert calls == [{}]                                  # get_server path used
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]
    prompt = channel.messages[0]
    interaction = _press(prompt, foothold_upload.REVIEW_LABEL)
    preview = interaction.ephemeral_messages[0]
    _apply(preview)
    assert _saves_path(server) in node.files
    assert preview.content.startswith("Foothold Config.lua (Normal) uploaded to Alpha.")
    assert "NEW" in preview.content
    assert prompt.deleted is True and message.deleted is True
    assert bot.audits and bot.audits[0]["server"] is server


def test_allowed_role_uploads_ww2_config(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server, "Foothold Config WW2.lua")] = WW2.replace(
        '"P-51D"', '"P-51D",\n    "Spitfire"').encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, WW2.encode(), filename="Foothold Config WW2.lua", server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    assert _embed_fields(preview.embed)["Config"] == "Foothold Config WW2.lua (WW2)"
    _apply(preview)
    assert _saves_path(server, "Foothold Config WW2.lua") in node.files
    assert _saves_path(server) not in node.files
    assert prompt.deleted is True and message.deleted is True


def test_non_foothold_lua_is_ignored(monkeypatch, tmp_path):
    cog, message, server, bot, channel, calls, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), filename="Script.lua")
    _run(cog, message)
    assert server.node.files == {} and server.node.writes == []
    assert channel.sent == [] and message.author.sent == []
    assert message.deleted is False and calls == [] and downloads == []


def test_bot_message_is_ignored(monkeypatch, tmp_path):
    cog, message, server, bot, channel, calls, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), author=_Member(bot=True))
    _run(cog, message)
    assert server.node.files == {} and channel.sent == [] and message.author.sent == []
    assert calls == []


def test_message_without_attachments_is_ignored(monkeypatch, tmp_path):
    cog, message, server, bot, channel, calls, _ = _setup(
        monkeypatch, tmp_path, attachments=[])
    _run(cog, message)
    assert server.node.files == {} and channel.sent == [] and message.author.sent == []
    assert calls == []


def test_disabled_uploads_are_ignored(monkeypatch, tmp_path):
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(),
        uploads={"enabled": False, "discord": ["DCS Admin"]})
    _run(cog, message)
    assert server.node.files == {} and channel.sent == [] and message.author.sent == []
    assert message.deleted is False


def test_role_not_allowed_is_ignored(monkeypatch, tmp_path):
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), role=("Pilot",))
    _run(cog, message)
    assert server.node.files == {} and channel.sent == [] and message.author.sent == []
    assert message.deleted is False


def test_non_member_without_member_lookup_is_refused(monkeypatch, tmp_path):
    server = _server(tmp_path)
    bot = _Bot([server], member=None)
    plugin = _Plugin({}, {"DEFAULT": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel()
    author = _NonMember()
    att = _Attachment("Foothold Config.lua", NORMAL.encode())
    downloads = _patch_download(monkeypatch, {att.filename: att.data})
    calls = _patch_get_server(monkeypatch, server)
    message = _Message(author, channel, [att])
    _run(_cog(bot, plugin), message)
    assert bot.get_member_calls == 1
    assert channel.sent == [foothold_commands.NON_MEMBER_SENTENCE]
    assert author.sent == []
    assert server.node.files == {} and calls == [] and downloads == []
    assert message.deleted is True


def test_non_member_resolved_through_get_member_is_accepted(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    member = _Member(("DCS Admin",))
    bot = _Bot([server], member=member)
    plugin = _Plugin({}, {"DEFAULT": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel()
    att = _Attachment("Foothold Config.lua", NORMAL.encode())
    _patch_download(monkeypatch, {att.filename: att.data})
    _patch_get_server(monkeypatch, server)
    message = _Message(_NonMember(), channel, [att])
    cog = _cog(bot, plugin)
    _run(cog, message)
    assert bot.get_member_calls == 1
    assert len(channel.messages) == 1
    prompt = channel.messages[0]
    interaction = _press(prompt, foothold_upload.REVIEW_LABEL)
    preview = interaction.ephemeral_messages[0]
    _apply(preview)
    assert _saves_path(server) in node.files
    assert message.deleted is True
    assert member.sent == []


def test_only_matching_attachment_is_handled(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({}, {"DEFAULT": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel()
    author = _Member()
    config_att = _Attachment("Foothold Config.lua", NORMAL.encode())
    other = _Attachment("notes.txt", b"hello")
    _patch_download(monkeypatch, {config_att.filename: config_att.data})
    _patch_get_server(monkeypatch, server)
    message = _Message(author, channel, [other, config_att])
    cog = _cog(bot, plugin)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    _apply(preview)
    assert _saves_path(server) in node.files


def test_multiple_config_attachments_are_each_written(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    node.files[_saves_path(server, "Foothold Config WW2.lua")] = WW2.replace(
        '"P-51D"', '"P-51D",\n    "Spitfire"').encode()
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({}, {"DEFAULT": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel()
    author = _Member()
    normal = _Attachment("Foothold Config.lua", NORMAL.encode())
    ww2 = _Attachment("Foothold Config WW2.lua", WW2.encode())
    _patch_download(monkeypatch, {normal.filename: normal.data, ww2.filename: ww2.data})
    _patch_get_server(monkeypatch, server)
    message = _Message(author, channel, [normal, ww2])
    cog = _cog(bot, plugin)
    prompt, interaction = _review(cog, message, channel)
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]   # one public prompt
    previews = interaction.ephemeral_messages
    assert len(previews) == 2
    assert all(isinstance(p.view, foothold_upload.FootholdConfigView) for p in previews)
    for preview in previews:
        _apply(preview)
    assert _saves_path(server) in node.files
    assert _saves_path(server, "Foothold Config WW2.lua") in node.files
    assert prompt.deleted is True and message.deleted is True


def _with_settings(text: str, lines: list[str]) -> str:
    return text + "\n" + "\n".join(lines) + "\n"


def test_preview_new_setting_shows_label_key_and_value(monkeypatch, tmp_path):
    incoming = NORMAL + '\n-- @gui label="Brand New"\nBrandNew = "abc"\n'
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, incoming.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    fields = _preview_embed_fields(interaction)
    assert fields["Changed values (0)"] == "No existing values changed"
    assert fields["New settings (1)"] == "• **Brand New** (`BrandNew`) = `abc`"
    assert "• **Brand New**" not in fields["Changed values (0)"]


def test_preview_caps_long_values_and_respects_closed_body(monkeypatch, tmp_path):
    long_value = "x" * 400
    incoming = NORMAL.replace('CustomScalar = "default"',
                              f'CustomScalar = "{long_value}"')
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, incoming.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    embed = _preview(interaction).embed
    changed = _embed_fields(embed)["Changed values (1)"]
    assert f"`{'x' * (foothold_upload.VALUE_LIMIT - 1)}…`" in changed
    assert "x" * (foothold_upload.VALUE_LIMIT + 1) not in changed
    assert len(changed) <= foothold_upload.FIELD_VALUE_LIMIT


def test_preview_has_no_technical_lines_or_raw_lua(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    assert preview.content is None
    rendered = preview.embed.title + "\n" + preview.embed.footer.text + "\n" + "\n".join(
        f"{field.name}\n{field.value}" for field in preview.embed.fields)
    for forbidden in ("Target:", "Changes:", "changed value(s)", "Press **Apply**",
                      "Incoming release", "new setting(s)", "-- Foothold release",
                      "FootholdLocale =", "NewSetting ="):
        assert forbidden not in rendered


def test_preview_embed_fields_are_within_discord_limits(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    embed = _preview(interaction).embed
    assert embed.title == "Foothold Config upload"
    assert len(embed.fields) <= foothold_upload.EMBED_FIELD_LIMIT
    for field in embed.fields:
        assert 0 < len(field.name) <= foothold_upload.FIELD_NAME_LIMIT
        assert 0 < len(field.value) <= foothold_upload.FIELD_VALUE_LIMIT
    total = (len(embed.title) + len(embed.footer.text)
             + sum(len(field.name) + len(field.value) for field in embed.fields))
    assert total <= foothold_upload.EMBED_CHAR_LIMIT


def test_preview_splits_many_changed_values_across_continuation_fields(monkeypatch, tmp_path):
    count = 60
    previous_text = _with_settings(NORMAL, [f"ManySetting{i} = {i}" for i in range(count)])
    incoming_text = _with_settings(
        NORMAL, [f"ManySetting{i} = {i + 1000}" for i in range(count)])
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = previous_text.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, incoming_text.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    embed = _preview(interaction).embed
    changed_fields = [field for field in embed.fields
                      if field.name.startswith("Changed values")]
    assert len(changed_fields) > 1
    assert [field.name for field in changed_fields] == [
        f"Changed values ({index}/{len(changed_fields)})"
        for index in range(1, len(changed_fields) + 1)]
    combined = "\n".join(field.value for field in changed_fields)
    for index in range(count):
        assert f"(`ManySetting{index}`): `{index}` -> `{index + 1000}`" in combined
    assert combined.count("• **") == count
    assert "... and" not in combined
    assert len(embed.fields) <= foothold_upload.EMBED_FIELD_LIMIT
    assert all(len(field.value) <= foothold_upload.FIELD_VALUE_LIMIT
               for field in changed_fields)


def test_preview_omits_items_only_at_the_discord_embed_limit(monkeypatch, tmp_path):
    count = 600
    previous_text = _with_settings(NORMAL, [f"ManySetting{i} = {i}" for i in range(count)])
    incoming_text = _with_settings(
        NORMAL, [f"ManySetting{i} = {i + 100000}" for i in range(count)])
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = previous_text.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, incoming_text.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    embed = _preview(interaction).embed
    changed_fields = [field for field in embed.fields
                      if field.name.startswith("Changed values")]
    combined = "\n".join(field.value for field in changed_fields)
    lines = combined.splitlines()
    item_lines = [line for line in lines if line.startswith("• ")]
    more_lines = [line for line in lines if line.startswith("... and ")]
    assert len(more_lines) == 1
    assert more_lines[0].endswith(" more")
    omitted = int(more_lines[0].split()[2])
    assert omitted > 0
    assert len(item_lines) + omitted == count
    assert len(embed.fields) <= foothold_upload.EMBED_FIELD_LIMIT
    for field in embed.fields:
        assert 0 < len(field.value) <= foothold_upload.FIELD_VALUE_LIMIT
    total = (len(embed.title) + len(embed.footer.text)
             + sum(len(field.name) + len(field.value) for field in embed.fields))
    assert total <= foothold_upload.EMBED_CHAR_LIMIT


def test_preview_create_from_scratch_lists_no_defaults_as_new(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    embed = _preview(interaction).embed
    fields = _embed_fields(embed)
    assert "Changed values" not in fields
    assert "New settings" not in fields
    assert "NewSetting" not in embed.to_dict().__repr__()
    assert "Allowed Planes Blue" not in embed.to_dict().__repr__()


# --------------------------------------------------------------- validation

def test_variant_is_read_from_content_not_filename(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server, "Foothold Config WW2.lua")] = WW2.replace(
        '"P-51D"', '"P-51D",\n    "Spitfire"').encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, WW2.encode(), filename="Foothold Config.lua", server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    assert _embed_fields(preview.embed)["Config"] == "Foothold Config WW2.lua (WW2)"
    _apply(preview)
    assert _saves_path(server, "Foothold Config WW2.lua") in node.files
    assert _saves_path(server) not in node.files


def test_both_variant_markers_are_rejected(monkeypatch, tmp_path):
    both = WW2.replace('AllowedWW2Planes = {', 'Era = "Modern"\nAllowedWW2Planes = {')
    cog, message, server, bot, channel, _, _ = _setup(monkeypatch, tmp_path, both.encode())
    prompt, interaction = _review(cog, message, channel)
    [issue] = interaction.ephemeral_messages
    assert server.node.files == {} and "Normal or WW2 variant" in issue.content
    assert message.deleted is True and issue.view is None


def test_no_variant_marker_is_rejected(monkeypatch, tmp_path):
    neither = NORMAL.replace('Era = "Modern"\n', '')
    cog, message, server, bot, channel, _, _ = _setup(monkeypatch, tmp_path, neither.encode())
    prompt, interaction = _review(cog, message, channel)
    [issue] = interaction.ephemeral_messages
    assert server.node.files == {} and "Normal or WW2 variant" in issue.content


def test_missing_foothold_locale_is_rejected(monkeypatch, tmp_path):
    no_locale = NORMAL.replace('FootholdLocale = "EN"\n', '')
    cog, message, server, bot, channel, _, _ = _setup(monkeypatch, tmp_path, no_locale.encode())
    prompt, interaction = _review(cog, message, channel)
    [issue] = interaction.ephemeral_messages
    assert server.node.files == {} and "FootholdLocale" in issue.content
    assert message.deleted is True


def test_empty_sectionless_config_is_rejected(monkeypatch, tmp_path):
    flat = 'Era = "Modern"\nFootholdLocale = "EN"\n'
    cog, message, server, bot, channel, _, _ = _setup(monkeypatch, tmp_path, flat.encode())
    prompt, interaction = _review(cog, message, channel)
    assert server.node.files == {} and interaction.ephemeral_messages[0].content


def test_invalid_lua_is_rejected(monkeypatch, tmp_path):
    broken = NORMAL + "if true then\n"
    cog, message, server, bot, channel, _, _ = _setup(monkeypatch, tmp_path, broken.encode())
    prompt, interaction = _review(cog, message, channel)
    [issue] = interaction.ephemeral_messages
    assert server.node.files == {} and "Could not upload" in issue.content
    assert message.deleted is True


def test_nul_and_escape_bytes_are_rejected(monkeypatch, tmp_path):
    for bad in (NORMAL.encode() + b"\x00", b"\x1b" + NORMAL.encode()):
        cog, message, server, bot, channel, _, _ = _setup(monkeypatch, tmp_path, bad)
        prompt, interaction = _review(cog, message, channel)
        [issue] = interaction.ephemeral_messages
        assert server.node.files == {} and "512 KB" in issue.content


def test_oversize_downloaded_bytes_are_rejected(monkeypatch, tmp_path):
    raw = NORMAL.encode() + b"--" + b"x" * (512 * 1024)
    cog, message, server, bot, channel, _, _ = _setup(monkeypatch, tmp_path, raw)
    prompt, interaction = _review(cog, message, channel)
    assert server.node.files == {} and "512 KB" in interaction.ephemeral_messages[0].content


def test_non_utf8_bytes_are_rejected(monkeypatch, tmp_path):
    cog, message, server, bot, channel, _, _ = _setup(monkeypatch, tmp_path, b"\xff\xfe\x00bad")
    prompt, interaction = _review(cog, message, channel)
    assert server.node.files == {} and interaction.ephemeral_messages[0].content


# --------------------------------------------------------------- preview + confirmation

def test_added_settings_list_shows_labels_keys_values(monkeypatch, tmp_path):
    extras = "\n".join(f"Extra{i} = {i}" for i in range(12))
    incoming = NORMAL.replace('NewSetting = "x"', extras)
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, incoming.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    fields = _preview_embed_fields(interaction)
    new = fields["New settings (13)"]
    for index in range(12):
        assert f"• **Extra{index}** (`Extra{index}`) = `{index}`" in new
    assert "• **Templates** (`Templates`) = `Fresh=true`" in new
    assert "... and" not in new
    assert "New settings (1/" not in new


def test_edited_scalar_and_table_cell_are_applied_not_overridden(monkeypatch, tmp_path):
    edited = (NORMAL.replace("PvP = true", "PvP = false")
              .replace('["Always"] = true', '["Always"] = false'))
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, edited.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    fields = _embed_fields(preview.embed)
    assert "Changed values (2)" in fields
    assert "No existing values changed" not in fields["Changed values (2)"]
    assert "• **PvP** (`PvP`): `true` -> `false`" in fields["Changed values (2)"]
    assert "• **Templates** (`Templates`):" in fields["Changed values (2)"]
    assert "`true` -> `false`" in fields["Changed values (2)"]
    assert "New settings" not in fields
    _apply(preview)
    merged = node.files[target].decode()
    parsed = configimport.read_config(merged)
    assert parsed.setting("PvP").value is False                    # uploaded scalar value
    assert parsed.setting("Templates").table.row("Always").value is False   # uploaded cell
    assert parsed.setting("CustomScalar").value == "default"       # uploaded setting
    assert target + ".bak" not in node.files
    assert message.deleted is True


def test_uploaded_values_override_old_saves_and_keep_new_markers(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    old = NORMAL_OLD.encode()
    node.files[target] = old
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    _apply(preview)
    merged_bytes = node.files[target]
    merged = merged_bytes.decode()
    parsed = configimport.read_config(merged)
    assert parsed.setting("Era").value == "Modern"
    assert parsed.setting("PvP").value is True                     # uploaded value applied
    assert parsed.setting("CustomScalar").value == "default"       # uploaded value applied
    planes = [row.value for row in parsed.setting("allowedPlanesBlue").string_list.active]
    assert planes == ["F-5E"]                                      # uploaded aircraft list
    assert "NewSetting" in merged and '["Fresh"]' in merged        # uploaded additions kept

    pending_raw = node.files[target + ".new.json"]
    revision = hashlib.sha256(merged_bytes).hexdigest()
    pending = missions.pending_items(pending_raw, revision)
    assert pending.get("NewSetting") == []
    assert pending.get("Templates") == ["Fresh"]

    assert target + ".bak" not in node.files
    assert message.deleted is True
    assert "NEW" in preview.content and "Alpha" in preview.content
    assert bot.audits and "Foothold Config" in bot.audits[0]["message"]
    saves_prefix = missions._join(server.instance.home, "Missions", missions.SAVES_SUBDIR, "")
    assert all(path.startswith(saves_prefix) for path in node.writes)
    assert not any(path.endswith(".miz") for path in node.writes)


def test_absent_saves_preview_says_created_and_apply_creates(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    fields = _embed_fields(preview.embed)
    assert "Changed values" not in fields
    assert "New settings" not in fields
    assert "NewSetting" not in preview.embed.to_dict().__repr__()
    assert node.writes == []
    _apply(preview)
    target = _saves_path(server)
    assert target in node.files
    assert node.files[target] == NORMAL.encode()
    assert target + ".new.json" not in node.files
    assert target + ".bak" not in node.files
    assert node.created_dirs                              # Saves folder created through node
    assert message.deleted is True and "uploaded to Alpha" in preview.content


def test_newer_existing_config_is_refused_with_reason(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    newer = NORMAL_OLD.replace("-- Foothold release: v6.7.2", "-- Foothold release: v9.9.9")
    node.files[target] = newer.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    [issue] = interaction.ephemeral_messages
    assert node.writes == []
    assert "newer than this release" in issue.content
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]
    assert message.deleted is True and issue.view is None


def test_older_uploaded_release_is_refused_with_reason(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    newer = NORMAL.replace("-- Foothold release: v6.7.2", "-- Foothold release: v9.9.9")
    node.files[target] = newer.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    [issue] = interaction.ephemeral_messages
    assert node.writes == []
    assert "The existing Config is newer than this release." in issue.content
    assert message.deleted is True and issue.view is None


def test_apply_writes_once_with_remember_true_and_edits_ephemeral_preview(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    calls = []
    original = missions.write_updated_config

    async def spy(server_, target_, current, text, *, previous=None, **kwargs):
        calls.append({"remember": kwargs.get("remember", False)})
        return await original(server_, target_, current, text, previous=previous, **kwargs)

    monkeypatch.setattr(missions, "write_updated_config", spy)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    apply_interaction = _apply(preview)

    assert calls == [{"remember": True}]
    assert apply_interaction.deferred is True
    assert preview.content == (
        "Foothold Config.lua (Normal) uploaded to Alpha.\n"
        "New settings are marked NEW in the web editor; the next mission start uses it.")
    assert preview.embed is None
    assert preview.view is None
    assert prompt.deleted is True and message.deleted is True
    assert len(bot.audits) == 1 and bot.audits[0]["server"] is server
    assert node.writes.count(target) == 1
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]
    assert message.author.sent == []


def test_double_click_apply_writes_only_once(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    view = preview.view
    _apply(preview, user=_Member(member_id=view.user_id))
    second = _press(preview, "apply", user=_Member(member_id=view.user_id), view=view)
    assert second.responses == [(foothold_upload.HANDLED_SENTENCE, True)]
    assert node.writes.count(target) == 1
    assert len(bot.audits) == 1


def test_cancel_does_not_write_and_edits_ephemeral_preview(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)

    cancel_interaction = _cancel(preview)

    assert preview.content == "Cancelled, nothing was changed."
    assert preview.embed is None
    assert preview.view is None
    assert cancel_interaction.edits == [
        {"content": "Cancelled, nothing was changed.", "view": None, "embed": None}]
    assert cancel_interaction.deferred is False
    assert node.files[target] == NORMAL_OLD.encode()
    assert node.writes == [] and bot.audits == []
    assert prompt.deleted is True and message.deleted is True
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]


def test_confirmation_timeout_edits_ephemeral_preview_without_write(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)

    asyncio.run(preview.view.on_timeout())

    assert preview.content == "That confirmation expired, nothing was changed."
    assert preview.view is None
    assert node.writes == [] and bot.audits == []
    assert prompt.deleted is True and message.deleted is True


def test_non_uploader_preview_press_is_refused_ephemerally(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    before = preview.embed.to_dict()

    refusal = _press(preview, "apply", user=_Member(member_id=999))

    assert refusal.responses == [(foothold_upload.NOT_UPLOADER_SENTENCE, True)]
    assert preview.embed.to_dict() == before
    assert preview.content is None
    assert preview.view is not None
    assert node.writes == [] and bot.audits == []


def test_stale_saves_on_apply_is_not_overwritten(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    changed = NORMAL_OLD.replace('PvP = false', 'PvP = true').encode()
    node.files[target] = changed                        # another editor saved meanwhile

    _apply(preview)

    assert preview.content == (
        "The Config changed while you were reviewing it. Upload the file again.")
    assert preview.view is None
    assert node.files[target] == changed and node.writes == []
    assert bot.audits == []


def test_write_failure_on_apply_is_reported_without_audit(monkeypatch, tmp_path):
    node = _FailingNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)

    _apply(preview)

    assert "Could not write Foothold Config.lua" in preview.content
    assert "Could not write Foothold Config Foothold" not in preview.content
    assert preview.view is None
    assert node.files[target] == NORMAL_OLD.encode()          # target untouched
    assert bot.audits == []


def test_message_is_deleted_even_when_delete_raises_not_found(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server,
        delete_error=discord.NotFound(types.SimpleNamespace(status=404, reason="gone"), "gone"))
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    _apply(preview)
    assert _saves_path(server) in node.files          # upload still completed
    assert message.deleted is False                   # delete raised NotFound, suppressed
    assert prompt.deleted is True


# --------------------------------------------------------------- server resolution

def test_server_selection_runs_before_prompt_and_preview(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, downloads = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    events = []

    async def fake_get_server(message, **kwargs):
        events.append("select")
        return server

    monkeypatch.setattr(foothold_commands.ServerUploadHandler, "get_server",
                        staticmethod(fake_get_server))
    original_send = channel.send

    async def recording_send(*args, **kwargs):
        events.append("prompt")
        return await original_send(*args, **kwargs)

    monkeypatch.setattr(channel, "send", recording_send)

    _run(cog, message)

    assert events == ["select", "prompt"]
    assert downloads == [] and node.writes == []
    assert channel.messages[0].content == foothold_upload.PROMPT_SENTENCE


def test_no_server_resolved_means_no_upload(monkeypatch, tmp_path):
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode())
    # Override the patched get_server to return no server.
    _patch_get_server(monkeypatch, None)
    _run(cog, message)
    assert server.node.files == {} and channel.sent == [] and message.author.sent == []
    assert message.deleted is False


def test_single_server_list_from_get_server_is_normalised(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({}, {"DEFAULT": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel()
    author = _Member()
    att = _Attachment("Foothold Config.lua", NORMAL.encode())
    _patch_download(monkeypatch, {att.filename: att.data})
    _patch_get_server(monkeypatch, [server])
    message = _Message(author, channel, [att])
    cog = _cog(bot, plugin)
    prompt, interaction = _review(cog, message, channel)
    _apply(_preview(interaction))
    assert _saves_path(server) in node.files


def test_uploads_channel_maps_to_its_instance(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({"DCS_Server": {"uploads": {"channel": 777}}},
                     {"DCS_Server": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel(channel_id=777)
    author = _Member()
    att = _Attachment("Foothold Config.lua", NORMAL.encode())
    _patch_download(monkeypatch, {att.filename: att.data})
    calls = _patch_get_server(monkeypatch, None)
    message = _Message(author, channel, [att])
    cog = _cog(bot, plugin)
    prompt, interaction = _review(cog, message, channel)
    assert calls == []                                   # channel mapping resolved the server
    _apply(_preview(interaction))
    assert _saves_path(server) in node.files


def test_uploads_channel_maps_a_node_shaped_block(monkeypatch, tmp_path):
    node = FakeNode(name="Node1")
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({"Node1": {"DCS_Server": {"uploads": {"channel": 778}}}},
                     {"DCS_Server": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel(channel_id=778)
    author = _Member()
    att = _Attachment("Foothold Config.lua", NORMAL.encode())
    _patch_download(monkeypatch, {att.filename: att.data})
    calls = _patch_get_server(monkeypatch, None)
    message = _Message(author, channel, [att])
    cog = _cog(bot, plugin)
    prompt, interaction = _review(cog, message, channel)
    assert calls == []
    _apply(_preview(interaction))
    assert _saves_path(server) in node.files


def test_default_uploads_channel_passes_channel_to_get_server(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({"DEFAULT": {"uploads": {"channel": 779}}},
                     {"DEFAULT": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel(channel_id=779)
    author = _Member()
    att = _Attachment("Foothold Config.lua", NORMAL.encode())
    _patch_download(monkeypatch, {att.filename: att.data})
    calls = _patch_get_server(monkeypatch, server)
    message = _Message(author, channel, [att])
    cog = _cog(bot, plugin)
    prompt, interaction = _review(cog, message, channel)
    assert calls == [{"channel_id": 779}]
    _apply(_preview(interaction))
    assert _saves_path(server) in node.files


def test_mismatched_uploads_channel_falls_back_to_get_server(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({"DCS_Server": {"uploads": {"channel": 777}}},
                     {"DCS_Server": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel(channel_id=1000)
    author = _Member()
    att = _Attachment("Foothold Config.lua", NORMAL.encode())
    _patch_download(monkeypatch, {att.filename: att.data})
    calls = _patch_get_server(monkeypatch, server)
    message = _Message(author, channel, [att])
    cog = _cog(bot, plugin)
    prompt, interaction = _review(cog, message, channel)
    assert calls == [{}]
    _apply(_preview(interaction))
    assert _saves_path(server) in node.files


# --------------------------------------------------------------- handler structure

def test_handler_is_a_server_upload_handler_subclass():
    assert issubclass(FootholdConfigUploadHandler, ServerUploadHandler)


def test_handler_takes_server_state_from_the_base_class(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    bot = _Bot([server], member=_Member())
    plugin = _Plugin({}, {"DEFAULT": {"uploads": {"discord": ["DCS Admin"]}}})
    channel = _Channel()
    att = _Attachment("Foothold Config.lua", NORMAL.encode())
    message = _Message(_Member(), channel, [att])
    _patch_download(monkeypatch, {att.filename: att.data})
    _CURRENT_BOT[0] = bot

    handler = FootholdConfigUploadHandler(plugin, server, message,
                                          [foothold_commands.CONFIG_UPLOAD_PATTERN.pattern])

    assert handler.plugin is plugin and handler.log is plugin.log
    assert handler.server is server and handler.node is node
    assert handler.channel is channel and handler.message is message
    assert handler.bot is bot
    assert [p.pattern for p in handler.patterns] == [foothold_upload.CONFIG_UPLOAD_PATTERN.pattern]


def test_listener_constructs_handler_with_resolved_server_message_and_pattern(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    built = []
    uploaded = []

    class _RecordingHandler:
        def __init__(self, plugin, server_, message_, patterns):
            built.append((plugin, server_, message_, patterns))

        async def upload(self, *args, **kwargs):
            uploaded.append(kwargs.get("attachments"))

    monkeypatch.setattr(foothold_commands, "FootholdConfigUploadHandler", _RecordingHandler)

    _run(cog, message)

    assert len(built) == 1
    plugin, server_, message_, patterns = built[0]
    assert plugin is cog.plugin and server_ is server and message_ is message
    assert patterns == [foothold_upload.CONFIG_UPLOAD_PATTERN.pattern]
    assert [[att.filename for att in batch] for batch in uploaded] == [["Foothold Config.lua"]]


def test_handler_upload_never_uses_the_directory_picker(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)

    async def no_render(self, *args, **kwargs):
        raise AssertionError("NodeUploadHandler.render() must not be used")

    monkeypatch.setattr(ServerUploadHandler, "render", no_render)

    prompt, interaction = _review(cog, message, channel)
    _apply(_preview(interaction))

    assert _saves_path(server) in node.files


# --------------------------------------------------------------- setup wiring

def test_on_message_is_registered_as_a_cog_listener():
    cog = foothold_commands.FootholdConfigUpload(_Bot(), _Plugin())
    assert [listener[1] for listener in cog.__cog_listeners__] == ["on_message"]


@pytest.fixture
def badge_session(monkeypatch):
    monkeypatch.setattr(missions, "_CONFIG_ADDITIONS", {})
    monkeypatch.setattr(missions, "_badge_instances", set())
    monkeypatch.setattr(missions, "_badge_session_start", 0.0)


def test_setup_adds_both_cogs(monkeypatch, badge_session):
    added = []

    class _FakeFoothold:
        def __init__(self, bot, listener):
            self.bot, self.listener = bot, listener
            self.log = logging.getLogger("foothold.tests")

    async def fake_add_cog(cog):
        added.append(cog)

    monkeypatch.setattr(foothold_commands, "Foothold", _FakeFoothold)
    bot = types.SimpleNamespace(add_cog=fake_add_cog, servers={})
    asyncio.run(foothold_commands.setup(bot))
    assert len(added) == 2
    assert isinstance(added[0], _FakeFoothold)
    assert isinstance(added[1], foothold_commands.FootholdConfigUpload)


@pytest.mark.asyncio
async def test_plugin_setup_clears_only_foothold_badges(tmp_path, monkeypatch, badge_session):
    node = FakeNode()
    servers = [_server(tmp_path / name, node, display=name) for name in ("Alpha", "Bravo")]
    bot = _Bot(servers)
    monkeypatch.setattr(foothold_commands, "Foothold", lambda *_: _Plugin())

    async def add_cog(cog):
        pass

    bot.add_cog = add_cog
    for server in servers:
        for name in ("Foothold Config.lua", "Foothold Config WW2.lua", "Foothold Config.gui.json",
                     "Foothold Config.lua.bak", "Foothold_Ranks.lua.staged", "Other.lua.new.json",
                     ".fhc/fhr_session.json", ".fhc/fhr_session_history.json"):
            node.files[_saves_path(server, name)] = b"keep"
    original = node.files.copy()
    for _ in range(2):  # Initial startup and a plugin reload in the same process.
        for server in servers:
            for name in ("Foothold Config.lua", "Foothold Config WW2.lua"):
                path = _saves_path(server, name)
                node.files[path + ".new.json"] = b"old badges"
                missions._CONFIG_ADDITIONS[node.name, missions._posix(path).casefold()] = ("old", {"Era": []})
        await foothold_commands.setup(bot)
        assert node.files == original
        assert not missions._CONFIG_ADDITIONS


@pytest.mark.asyncio
async def test_late_instance_keeps_new_badges(tmp_path, badge_session):
    await missions.start_badge_session(())
    server = _server(tmp_path)
    server.is_remote = True
    server.instance.home = tmp_path.as_posix()
    normal = _saves_path(server) + ".new.json"
    ww2 = _saves_path(server, "Foothold Config WW2.lua") + ".new.json"
    server.node.files.update({normal: b"old", ww2: b"new"})

    async def list_files(path, *, pattern):
        name = path + "/" + pattern
        return [(name, 3, missions._badge_session_start + (1 if name == ww2 else -1))]

    server.node.list_files = list_files
    await missions.read_saves(server, missions.ConfigTarget("Normal"))
    assert server.node.files == {ww2: b"new"}
    server.node.files[normal] = b"review later"
    await missions.read_saves(server, missions.ConfigTarget("WW2"))
    assert server.node.files == {normal: b"review later", ww2: b"new"}


@pytest.mark.asyncio
async def test_badge_cleanup_continues_after_a_locked_file(tmp_path, badge_session, caplog):
    server = _server(tmp_path)
    locked = _saves_path(server) + ".new.json"
    ww2 = _saves_path(server, "Foothold Config WW2.lua") + ".new.json"
    server.node.files.update({locked: b"locked", ww2: b"old"})

    async def remove(path):
        if path == locked:
            raise PermissionError("locked")
        server.node.files.pop(path)

    server.node.remove_file = remove
    await missions.start_badge_session([server])
    assert server.node.files == {locked: b"locked"}
    assert "could not clear NEW markers" in caplog.text


# --------------------------------------------------------------- detection helper

@pytest.mark.parametrize(("filename", "expected"), [
    ("Foothold Config.lua", True),
    ("Foothold Config WW2.lua", True),
    ("foothold_config_v4.lua", True),
    ("Foothold-Config-4.5.lua", True),
    ("FOOTHOLD CONFIG.LUA", True),
    ("Script.lua", False),
    ("Foothold Script.lua", False),
    ("Foothold Config.txt", False),
    ("Foothold Config.lua.bak", False),
])
def test_config_filename_detection(filename, expected):
    assert foothold_upload.is_config_upload(filename) is expected


def test_upload_cog_has_awaitable_on_ready():
    import inspect

    cog = _cog(types.SimpleNamespace(), types.SimpleNamespace(log=None))
    assert inspect.iscoroutinefunction(cog.on_ready)
    assert asyncio.run(cog.on_ready()) is None


# --------------------------------------------------------------- admin console link

def _console_yaml(block: str) -> str:
    return "DEFAULT:\n" + block


def _console_node(tmp_path, block: str = "  frontend: true\n"):
    """A node whose config dir carries services/webservice.yaml with *block* in DEFAULT."""
    services = tmp_path / "services"
    services.mkdir(parents=True, exist_ok=True)
    (services / "webservice.yaml").write_text(_console_yaml(block), encoding="utf-8")
    return types.SimpleNamespace(config_dir=str(tmp_path))


def _console_server(name: str = "Alpha"):
    return types.SimpleNamespace(name=name)


def _enable_console(tmp_path, node, block: str = "  frontend: true\n") -> str:
    """Write an enabled webservice config beside the node; returns the expected editor URL."""
    services = tmp_path / "services"
    services.mkdir(parents=True, exist_ok=True)
    (services / "webservice.yaml").write_text(_console_yaml(block), encoding="utf-8")
    node.config_dir = str(tmp_path)
    return (f"http://localhost:9876{foothold_page.EDITOR_PATH}"
            "?server=Alpha&config=Normal")


def _link_buttons(view) -> list:
    return [item for item in view.children if item.style == discord.ButtonStyle.link]


def test_console_editor_url_is_none_without_webservice_config(tmp_path):
    assert foothold_upload.console_editor_url(
        types.SimpleNamespace(config_dir=str(tmp_path)), _console_server(), "Normal") is None


def test_console_editor_url_is_none_without_config_dir():
    assert foothold_upload.console_editor_url(
        types.SimpleNamespace(), _console_server(), "Normal") is None


def test_console_editor_url_is_none_when_frontend_false(tmp_path):
    node = _console_node(tmp_path, "  frontend: false\n")
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") is None


def test_console_editor_url_is_none_when_frontend_absent(tmp_path):
    node = _console_node(tmp_path, "  port: 9876\n")
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") is None


def test_console_editor_url_is_none_when_config_unreadable(tmp_path):
    services = tmp_path / "services"
    services.mkdir(parents=True)
    (services / "webservice.yaml").write_text("DEFAULT: [broken\n", encoding="utf-8")
    node = types.SimpleNamespace(config_dir=str(tmp_path))
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") is None


def test_console_editor_url_is_none_when_config_not_a_mapping(tmp_path):
    services = tmp_path / "services"
    services.mkdir(parents=True)
    (services / "webservice.yaml").write_text("- a list\n", encoding="utf-8")
    node = types.SimpleNamespace(config_dir=str(tmp_path))
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") is None


def test_console_editor_url_defaults_to_localhost_9876(tmp_path):
    node = _console_node(tmp_path)
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") == (
        "http://localhost:9876/foothold/editor?server=Alpha&config=Normal")


def test_console_editor_url_uses_custom_port(tmp_path):
    node = _console_node(tmp_path, "  frontend: true\n  port: 8443\n")
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") == (
        "http://localhost:8443/foothold/editor?server=Alpha&config=Normal")


@pytest.mark.parametrize(("base", "expected"), [
    ("https://dcs.example.org", "https://dcs.example.org"),
    ("https://dcs.example.org/", "https://dcs.example.org"),
    ("http://10.0.0.5:9000/", "http://10.0.0.5:9000"),
])
def test_console_editor_url_uses_public_base_url(tmp_path, base, expected):
    node = _console_node(
        tmp_path, f'  frontend: true\n  port: 8443\n  auth:\n    public_base_url: "{base}"\n')
    assert foothold_upload.console_editor_url(node, _console_server(), "WW2") == (
        f"{expected}/foothold/editor?server=Alpha&config=WW2")


@pytest.mark.parametrize("base", ["ftp://dcs.example.org", "dcs.example.org", "http://",
                                  "javascript:alert(1)"])
def test_console_editor_url_is_none_for_malformed_base(tmp_path, base):
    node = _console_node(
        tmp_path, f'  frontend: true\n  auth:\n    public_base_url: "{base}"\n')
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") is None


def test_console_editor_url_encodes_server_and_variant(tmp_path):
    node = _console_node(tmp_path)
    url = foothold_upload.console_editor_url(node, _console_server("DCS Server & Co"), "WW2")
    assert url == ("http://localhost:9876/foothold/editor"
                   "?server=DCS%20Server%20%26%20Co&config=WW2")


def test_console_editor_url_applies_process_console_prefix(tmp_path, monkeypatch):
    from services.webservice import mount

    monkeypatch.setattr(mount, "_PREFIX", mount._PREFIX)
    mount.install_console_mount(
        types.SimpleNamespace(state=types.SimpleNamespace()),
        types.SimpleNamespace(sites=[types.SimpleNamespace(is_root=True, enabled=True)]))
    node = _console_node(tmp_path)
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") == (
        "http://localhost:9876/console/foothold/editor?server=Alpha&config=Normal")


def test_console_editor_url_uses_running_service_config_and_app_prefix(monkeypatch, tmp_path):
    app = types.SimpleNamespace(state=types.SimpleNamespace(webui_console_prefix="/console"))
    service = types.SimpleNamespace(
        get_config=lambda: {"frontend": True, "port": 9000}, app=app)
    monkeypatch.setattr(ServiceRegistry, "get", classmethod(lambda cls, name: service))
    node = types.SimpleNamespace(config_dir=str(tmp_path))       # no config file at all
    assert foothold_upload.console_editor_url(node, _console_server(), "Normal") == (
        "http://localhost:9000/console/foothold/editor?server=Alpha&config=Normal")


def test_preview_view_has_no_console_link_before_apply_even_when_enabled(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    url = _enable_console(tmp_path, node)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)

    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)

    view = preview.view
    assert isinstance(view, foothold_upload.FootholdConfigView)
    assert [item.label for item in view.children] == ["Apply", "Cancel"]
    assert _link_buttons(view) == []
    assert view.url == url
    assert url not in preview.embed.to_dict().__repr__()
    assert url not in prompt.content
    assert _link_buttons(prompt.view) == []

    _apply(preview)
    assert [(item.label, item.url) for item in _link_buttons(preview.view)] == [
        ("Open in admin console", url)]


def test_preview_view_has_no_console_link_when_disabled(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    _enable_console(tmp_path, node, "  frontend: false\n")
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)

    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)

    assert [item.label for item in preview.view.children] == ["Apply", "Cancel"]
    assert _link_buttons(preview.view) == []


def test_apply_result_keeps_the_console_link(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    url = _enable_console(tmp_path, node)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)

    _apply(preview)

    assert "uploaded to Alpha" in preview.content
    assert preview.content.startswith("Foothold Config.lua (Normal) uploaded to Alpha.")
    assert preview.embed is None
    view = preview.view
    assert view is not None
    assert [item.label for item in view.children] == ["Open in admin console"]
    assert [(item.label, item.url) for item in _link_buttons(view)] == [
        ("Open in admin console", url)]
    assert url not in preview.content
    assert channel.sent == [foothold_upload.PROMPT_SENTENCE]


def test_apply_success_without_console_has_no_link_button(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    _enable_console(tmp_path, node, "  frontend: false\n")
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)

    _apply(preview)

    assert "uploaded to Alpha" in preview.content
    assert preview.embed is None
    assert preview.view is None


def test_apply_failure_drops_the_console_link(monkeypatch, tmp_path):
    node = _FailingNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    _enable_console(tmp_path, node)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)

    _apply(preview)

    assert "Could not write Foothold Config.lua" in preview.content
    assert preview.view is None


def test_stale_apply_drops_the_console_link(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    target = _saves_path(server)
    node.files[target] = NORMAL_OLD.encode()
    _enable_console(tmp_path, node)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)
    prompt, interaction = _review(cog, message, channel)
    preview = _preview(interaction)
    node.files[target] = NORMAL_OLD.replace('PvP = false', 'PvP = true').encode()

    _apply(preview)

    assert preview.content == foothold_upload.STALE_SENTENCE
    assert preview.view is None


def test_unchanged_notice_has_no_console_link_even_when_enabled(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL.encode()
    url = _enable_console(tmp_path, node)
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)

    prompt, interaction = _review(cog, message, channel)

    [notice] = interaction.ephemeral_messages
    assert notice.content == "Foothold Config.lua for Alpha is unchanged."
    assert notice.embed is None
    assert notice.view is None
    assert url not in notice.content
    assert url not in prompt.content


def test_error_and_validation_messages_never_carry_the_console_link(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL_OLD.encode()
    url = _enable_console(tmp_path, node)
    broken = NORMAL + "if true then\n"
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, broken.encode(), server=server)

    prompt, interaction = _review(cog, message, channel)

    [issue] = interaction.ephemeral_messages
    assert "Could not upload Foothold Config.lua" in issue.content
    assert issue.view is None
    assert url not in issue.content
    assert "Open in admin console" not in issue.content
    assert url not in prompt.content
    assert _link_buttons(prompt.view) == []
    assert message.author.sent == []


def test_unchanged_notice_has_no_console_link_when_disabled(monkeypatch, tmp_path):
    node = FakeNode()
    server = _server(tmp_path, node)
    node.files[_saves_path(server)] = NORMAL.encode()
    _enable_console(tmp_path, node, "  frontend: false\n")
    cog, message, server, bot, channel, _, _ = _setup(
        monkeypatch, tmp_path, NORMAL.encode(), server=server)

    prompt, interaction = _review(cog, message, channel)

    [notice] = interaction.ephemeral_messages
    assert notice.view is None
    assert "Open in admin console" not in notice.content
    assert "localhost:9876" not in notice.content
