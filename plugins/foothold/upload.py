"""Discord upload of Foothold Config .lua files into a server's Saves folder."""

from __future__ import annotations

import posixpath
import re
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

import aiohttp
import discord

from core import DEFAULT_TAG, Server, ServerUploadHandler
from core.utils.yaml_helper import new_yaml

from . import configdoc, configimport, filesupdate, missions

if TYPE_CHECKING:
    from .report import Foothold

#: Attachment name of a Foothold Config (basename, case-insensitive).
CONFIG_UPLOAD_PATTERN = re.compile(r"(?i)^foothold[ _-]*config.*\.lua$")
#: Same rule as the web editor's Config upload.
UPLOAD_LIMIT = 512 * 1024
#: Seconds the public Review button prompt waits for a press.
PROMPT_TIMEOUT = 300
#: Seconds the upload confirmation waits for Apply or Cancel.
CONFIRM_TIMEOUT = 120
#: Public upload prompt and its button labels (no Config values or preview).
REVIEW_LABEL = "Review uploaded Foothold Config"
CANCEL_LABEL = "Cancel"
PROMPT_SENTENCE = ("A Foothold Config file is about to be uploaded; nothing is written "
                   "until you review and apply it.\nPress **Review uploaded Foothold Config** "
                   "to review it, or **Cancel** to discard it.")
#: Wording when the Saves Config changed between preview and Apply.
STALE_SENTENCE = "The Config changed while you were reviewing it. Upload the file again."
CANCELLED_SENTENCE = "Cancelled, nothing was changed."
EXPIRED_SENTENCE = "That confirmation expired, nothing was changed."
NOT_UPLOADER_SENTENCE = "This is not your upload."
HANDLED_SENTENCE = "This upload was already handled."
UPLOAD_ERROR_SENTENCE = "Error while uploading. Check the DCSServerBot log."
#: Label of the link button opening the web admin console's Foothold editor.
CONSOLE_LINK_LABEL = "Open in admin console"
#: Console port used when services/webservice.yaml states none.
DEFAULT_CONSOLE_PORT = 9876


def _basename(filename: str) -> str:
    return posixpath.basename(str(filename).replace("\\", "/"))


def _webservice_service():
    """The running WebService instance, or None when this process does not host one."""
    try:
        from core.services.registry import ServiceRegistry
        service = ServiceRegistry.get("WebService")
    except Exception:
        return None
    return service if callable(getattr(service, "get_config", None)) else None


def _console_block(node) -> tuple[dict, object] | tuple[None, None]:
    """The webservice DEFAULT block and the running service's app; (None, None) when absent."""
    service = _webservice_service()
    app = getattr(service, "app", None) if service is not None else None
    if service is not None:
        try:
            block = service.get_config()
        except Exception:
            block = None
        if isinstance(block, dict) and block:
            return block, app
    config_dir = getattr(node, "config_dir", None)
    if not config_dir:
        return None, None
    path = Path(config_dir) / "services" / "webservice.yaml"
    try:
        data = new_yaml().load(path.read_text(encoding="utf-8"))
    except Exception:
        return None, None
    if not isinstance(data, dict):
        return None, None
    block = data.get(DEFAULT_TAG)
    if not isinstance(block, dict) or not block:
        return None, None
    return block, app


def _console_base(block: dict) -> str | None:
    """The browsable console address from a webservice block, or None when it is malformed."""
    auth = block.get("auth") if isinstance(block.get("auth"), dict) else {}
    base = str(auth.get("public_base_url") or "").strip()
    if not base:
        base = f"http://localhost:{block.get('port') or DEFAULT_CONSOLE_PORT}"
    base = base.rstrip("/")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return base


def console_editor_url(node, server, variant: str) -> str | None:
    """Absolute URL of the Foothold editor for *server*/*variant*, or None when no console is served.

    Only a webservice config with ``frontend: true`` (the admin console switch) and a browsable
    http(s) address produces a URL; a missing, disabled or malformed config yields None.
    """
    block, app = _console_block(node)
    if not block or not block.get("frontend", False):
        return None
    base = _console_base(block)
    if base is None:
        return None
    try:
        from services.webservice import mount
        from .webui import EDITOR_PATH
    except Exception:
        return None
    path = mount.url(EDITOR_PATH, app=app)
    name = getattr(server, "name", "") or ""
    query = (f"?server={quote(str(name), safe='')}"
             f"&config={quote(str(variant or ''), safe='')}")
    return base + path + query


def _console_link_view(url: str | None) -> discord.ui.View | None:
    """A view carrying only the console link button, or None when there is no console URL."""
    if not url:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label=CONSOLE_LINK_LABEL,
                                   style=discord.ButtonStyle.link, url=url))
    return view


def is_config_upload(filename: str) -> bool:
    """True for a Foothold Config .lua attachment name (never an ordinary script)."""
    return bool(CONFIG_UPLOAD_PATTERN.fullmatch(_basename(filename)))


async def download_attachment(att: discord.Attachment, node) -> bytes:
    """Fetch the attachment bytes through the bot node's HTTP proxy."""
    async with aiohttp.ClientSession() as session:
        async with session.get(att.url, proxy=getattr(node, "proxy", None),
                               proxy_auth=getattr(node, "proxy_auth", None)) as response:
            if response.status != 200:
                raise OSError(f"Error {response.status} while reading the uploaded Config.")
            return await response.read()


def parse_config_upload(raw: bytes, filename: str) -> tuple[str, object]:
    """Validate an uploaded Config and return its (content-defined variant, parsed document)."""
    if not _basename(filename).lower().endswith(".lua"):
        raise ValueError("Choose a Foothold Config.lua file.")
    if not 0 < len(raw) <= UPLOAD_LIMIT or b"\x00" in raw or raw.startswith(b"\x1b"):
        raise ValueError("Choose a UTF-8 Lua Config up to 512 KB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError("Choose a UTF-8 Lua Config up to 512 KB.") from error
    incoming = configimport.read_config(text)
    if "FootholdLocale" not in incoming or not incoming.sections:
        raise ValueError("Choose a Foothold Config.lua file that carries the FootholdLocale setting.")
    has_era, has_ww2 = "Era" in incoming, "AllowedWW2Planes" in incoming
    if has_era == has_ww2:
        raise ValueError("Choose a Foothold Config matching its Normal or WW2 variant.")
    return ("Normal" if has_era else "WW2"), incoming


def _effective_config_text(entry: str, incoming, previous) -> str:
    """Validate the uploaded Config as the authoritative source and guard against downgrades."""
    ww2 = missions.config_variant(entry) == "WW2"
    if previous is not None:
        if ("Era" in previous) == ww2 or ("AllowedWW2Planes" in previous) != ww2:
            raise ValueError("Check the existing Config before updating this mission.")
        old = (getattr(previous, "stamps", None) or {}).get("release")
        new = (getattr(incoming, "stamps", None) or {}).get("release")
        if old and new and filesupdate._version(old.value) > filesupdate._version(new.value):
            raise ValueError("The existing Config is newer than this release.")
    return missions.merged_config(entry, incoming, None, "")


def _count_changed_values(previous, saved, *, exclude=()) -> int:
    """Count existing settings whose value differs between Saves and the merged Config."""
    changed = 0
    for key, setting in saved.settings_by_key.items():
        if (not setting.section or setting.gui.testing
                or key in configdoc.INTERNAL_SETTINGS or setting.raw_fallback or key in exclude):
            continue
        old = previous.settings_by_key.get(key)
        if old is None:
            continue
        if setting.value != old.value:
            changed += 1
    return changed


def preview_text(server, target, variant: str, current, previous, incoming, merged_text: str) -> str:
    """Confirmation prompt: server, target, release stamp, create/update and change counts only."""
    parsed = configdoc.parse(merged_text)
    if previous is not None:
        added = configimport.additions(previous, parsed)
        changed = _count_changed_values(previous, parsed, exclude=added)
    else:
        changed, added = 0, {}
    lines = [
        f"**Update Foothold Config** — {server.display_name}",
        f"Target: `{target.filename}` ({variant})",
        f"Action: {'update the existing Config' if current.present else 'create a new Config'}",
    ]
    stamp = incoming.stamps.get("release") if getattr(incoming, "stamps", None) else None
    if stamp is not None and getattr(stamp, "value", ""):
        lines.append(f"Incoming release: {stamp.value}")
    lines.append(
        f"Changes: {changed} changed value(s), {len(added)} new setting(s) "
        "marked NEW in the web editor.")
    if added:
        keys = sorted(added)
        shown = ", ".join(f"`{key}`" for key in keys[:10])
        if len(keys) > 10:
            shown += f", … and {len(keys) - 10} more"
        lines.append(f"New settings: {shown}")
    lines.append("Press **Apply** to write this Config, or **Cancel** to discard it.")
    return "\n".join(lines)


async def _delete_message(message) -> None:
    """Delete a message when still present, ignoring Discord API failures."""
    if message is None:
        return
    with suppress(discord.NotFound, discord.Forbidden, discord.HTTPException):
        await message.delete()


class FootholdConfigView(discord.ui.View):
    """Apply / Cancel under an ephemeral Config preview; only the uploader can press.

    A given ``url`` adds the admin console link button alongside Apply/Cancel.
    """

    def __init__(self, user_id: int, action, url: str | None = None):
        super().__init__(timeout=CONFIRM_TIMEOUT)
        self.user_id = user_id
        self.action = action
        self.url = url
        self.message = None
        self.decided = False
        if url:
            self.add_item(discord.ui.Button(label=CONSOLE_LINK_LABEL,
                                            style=discord.ButtonStyle.link, url=url))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if getattr(interaction.user, "id", None) == self.user_id:
            return True
        await interaction.response.send_message(NOT_UPLOADER_SENTENCE, ephemeral=True)
        return False

    async def _refuse(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(HANDLED_SENTENCE, ephemeral=True)

    @discord.ui.button(label="Apply", style=discord.ButtonStyle.success)
    async def apply(self, interaction: discord.Interaction, button):
        if self.decided:
            await self._refuse(interaction)
            return
        self.decided = True
        self.stop()
        await interaction.response.defer(ephemeral=True)
        try:
            content, ok = await self.action()
        except Exception as ex:
            content, ok = f"❌ {ex}", False
        await interaction.edit_original_response(content=content,
                                                 view=_console_link_view(self.url) if ok else None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button):
        if self.decided:
            await self._refuse(interaction)
            return
        self.decided = True
        self.stop()
        await interaction.response.edit_message(content=CANCELLED_SENTENCE, view=None)

    async def on_timeout(self) -> None:
        if self.decided:
            return
        self.decided = True
        if self.message is not None:
            with suppress(discord.HTTPException):
                await self.message.edit(content=EXPIRED_SENTENCE, view=None)


class FootholdReviewView(discord.ui.View):
    """Public upload prompt with uploader-only Review and Cancel; deletes prompt and upload."""

    def __init__(self, user_id: int, action, upload_message: discord.Message, log=None):
        super().__init__(timeout=PROMPT_TIMEOUT)
        self.user_id = user_id
        self.action = action
        self.upload_message = upload_message
        self.log = log
        self.message = None
        self.handled = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if getattr(interaction.user, "id", None) == self.user_id:
            return True
        await interaction.response.send_message(NOT_UPLOADER_SENTENCE, ephemeral=True)
        return False

    async def _delete_public(self) -> None:
        await _delete_message(self.message)
        await _delete_message(self.upload_message)

    @discord.ui.button(label=REVIEW_LABEL, style=discord.ButtonStyle.primary)
    async def review(self, interaction: discord.Interaction, button):
        if self.handled:
            await interaction.response.send_message(HANDLED_SENTENCE, ephemeral=True)
            return
        self.handled = True
        self.stop()
        try:
            await self.action(interaction)
        except Exception as ex:
            if self.log is not None:
                self.log.exception(ex)
            with suppress(discord.HTTPException):
                await interaction.followup.send(UPLOAD_ERROR_SENTENCE, ephemeral=True, wait=True)
        finally:
            await self._delete_public()

    @discord.ui.button(label=CANCEL_LABEL, style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button):
        if self.handled:
            await interaction.response.send_message(HANDLED_SENTENCE, ephemeral=True)
            return
        self.handled = True
        self.stop()
        with suppress(discord.HTTPException):
            await interaction.response.send_message(CANCELLED_SENTENCE, ephemeral=True)
        await self._delete_public()

    async def on_timeout(self) -> None:
        if self.handled:
            return
        self.handled = True
        await self._delete_public()


class FootholdConfigUploadHandler(ServerUploadHandler):
    """Validate an uploaded Foothold Config, preview it and write it to the Saves target."""

    def __init__(self, plugin: Foothold, server: Server, message: discord.Message,
                 patterns: list[str]):
        super().__init__(server, message, patterns)
        self.plugin = plugin
        self.log = plugin.log

    async def _download(self, att: discord.Attachment) -> bytes:
        return await download_attachment(att, self.node)

    async def _apply(self, target, variant: str, incoming, entry: str, current,
                     filename: str) -> tuple[str, bool]:
        """Write the uploaded Config; returns the result sentence and whether the write succeeded."""
        try:
            fresh = await missions.read_saves(self.server, target)
            if fresh.present != current.present or fresh.revision != current.revision:
                return STALE_SENTENCE, False
            previous = configimport.read_config(fresh.text) if fresh.present else None
            text = _effective_config_text(entry, incoming, previous)
            result = await missions.write_updated_config(self.server, target, fresh, text,
                                                         previous=previous, remember=True)
        except (ValueError, OSError, RuntimeError) as ex:
            return f"Could not write {target.filename} for {self.server.display_name}: {ex}", False
        if not result.ok:
            if result.status == "stale":
                return STALE_SENTENCE, False
            return (f"Could not write {target.filename} for "
                    f"{self.server.display_name}: {result.error or result.status}", False)
        await self.bot.audit(f'uploaded Foothold Config "{filename}" ({variant})',
                             server=self.server, user=self.message.author)
        return (f"{target.filename} ({variant}) uploaded to {self.server.display_name}.\n"
                "New settings are marked NEW in the web editor; the next mission start uses it.",
                True)

    async def _review_attachment(self, att: discord.Attachment, reply) -> None:
        """Validate one attachment and send its preview or error through ``reply``."""
        filename = _basename(att.filename)
        if getattr(att, "size", 0) and att.size > UPLOAD_LIMIT:
            await reply("Choose a UTF-8 Lua Config up to 512 KB.")
            return
        try:
            raw = await self._download(att)
            variant, incoming = parse_config_upload(raw, filename)
            target = missions.ConfigTarget(variant)
            current = await missions.read_saves(self.server, target)
            previous = configimport.read_config(current.text) if current.present else None
            entry = f"l10n/DEFAULT/{missions.CONFIG_FILES[variant]}"
            text = _effective_config_text(entry, incoming, previous)
            url = console_editor_url(self.node, self.server, variant)
            if current.present and text == current.text:
                await reply(f"{target.filename} for {self.server.display_name} is unchanged.",
                            view=_console_link_view(url))
                return
        except (ValueError, OSError, RuntimeError) as ex:
            await reply(f"Could not upload {filename}: {ex}")
            return

        async def action() -> tuple[str, bool]:
            return await self._apply(target, variant, incoming, entry, current, filename)

        view = FootholdConfigView(self.message.author.id, action, url=url)
        content = preview_text(self.server, target, variant, current, previous, incoming, text)
        view.message = await reply(content, view=view)

    async def _review_action(self, interaction: discord.Interaction, attachments) -> None:
        """Defer ephemerally, validate each attachment, then remove the public prompt."""
        await interaction.response.defer(thinking=True, ephemeral=True)
        first = True

        async def reply(content: str, view=None):
            nonlocal first
            if first:
                first = False
                original = await interaction.original_response()
                await original.edit(content=content, view=view)
                return original
            return await interaction.followup.send(content, view=view, ephemeral=True, wait=True)

        try:
            for att in attachments:
                await self._review_attachment(att, reply)
        except Exception as ex:
            self.log.exception(ex)
            with suppress(discord.HTTPException):
                await reply(UPLOAD_ERROR_SENTENCE)

    async def upload(self, base_dir: str | None = None, ignore_list: list[str] | None = None,
                     attachments: list[discord.Attachment] | None = None):
        """Post the public Review prompt; the Saves target is fixed, never a picked directory."""
        if not attachments:
            attachments = [att for att in self.message.attachments
                           if is_config_upload(att.filename)]
        if not attachments:
            return

        async def review(interaction):
            await self._review_action(interaction, attachments)

        view = FootholdReviewView(self.message.author.id, review, self.message, log=self.log)
        prompt_posted = False
        try:
            view.message = await self.message.reply(PROMPT_SENTENCE, view=view, mention_author=False)
            prompt_posted = True
        except Exception as ex:
            self.log.exception(ex)
            with suppress(discord.HTTPException):
                await self.channel.send(UPLOAD_ERROR_SENTENCE)
        finally:
            if not prompt_posted:
                await _delete_message(self.message)
