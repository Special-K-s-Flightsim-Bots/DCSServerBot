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

from . import configdoc, configimport, filesupdate, guimetadata, missions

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
#: Preview embed framing.
EMBED_TITLE = "Foothold Config upload"
EMBED_FOOTER = "Nothing is written until you press Apply."
#: Discord embed limits applied while building the preview.
FIELD_NAME_LIMIT = 256
FIELD_VALUE_LIMIT = 1024
EMBED_FIELD_LIMIT = 25
EMBED_CHAR_LIMIT = 6000
#: Longest display of a single value or label inside a preview line.
VALUE_LIMIT = 80
LABEL_LIMIT = 80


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


def _value_text(value) -> str:
    """Render a parsed Config value as compact human-readable text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_value_text(key)}={_value_text(item)}"
                               for key, item in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_value_text(item) for item in value) + "]"
    return str(value)


def _setting_display(setting) -> str:
    if setting.raw_fallback:
        return setting.raw_value
    return _value_text(setting.value)


def _display_item(text, limit: int) -> str:
    """Collapse whitespace and cap a preview label or value, escaping backticks."""
    collapsed = " ".join(str(text).split()).replace("`", "'")
    if len(collapsed) > limit:
        collapsed = collapsed[:limit - 1] + "…"
    return collapsed


def _display_label(text) -> str:
    return _display_item(text, LABEL_LIMIT)


def _display_value(text) -> str:
    return _display_item(text, VALUE_LIMIT)


def _changed_settings(previous, saved, *, exclude=()) -> list[tuple[str, str, object, object]]:
    """Existing settings whose value differs between Saves and the merged Config."""
    changed = []
    for key, setting in saved.settings_by_key.items():
        if (not setting.section or setting.gui.testing
                or key in configdoc.INTERNAL_SETTINGS or setting.raw_fallback or key in exclude):
            continue
        old = previous.settings_by_key.get(key)
        if old is None:
            continue
        if setting.value != old.value:
            label = guimetadata.setting_label(
                key, setting.label if setting.label is not None else old.label)
            changed.append((key, _display_label(label), old, setting))
    return changed


def _changed_line(key: str, label: str, old, new) -> str:
    return (f"• **{label}** (`{key}`): "
            f"`{_display_value(_setting_display(old))}` -> "
            f"`{_display_value(_setting_display(new))}`")


def _addition_display(setting, identifiers: list[str]) -> str:
    """Value shown for an added setting, or the added identifiers of an existing setting."""
    if not identifiers:
        return _setting_display(setting)
    if setting.string_list:
        return ", ".join(str(item) for item in identifiers)
    if setting.table:
        rows = {str(row.key): row for row in setting.rows}
        parts = []
        for identifier in identifiers:
            row = rows.get(str(identifier))
            if row is None:
                parts.append(str(identifier))
            elif row.value_type == "raw":
                parts.append(f"{identifier}={row.value_raw}")
            else:
                parts.append(f"{identifier}={_value_text(row.value)}")
        return ", ".join(parts)
    return ", ".join(str(item) for item in identifiers)


def _added_settings(previous, saved, added: dict[str, list[str]]) -> list[tuple[str, str, str]]:
    """Added settings in document order with their display label and incoming value."""
    rows = []
    for key, setting in saved.settings_by_key.items():
        identifiers = added.get(key)
        if identifiers is None:
            continue
        label = guimetadata.setting_label(key, setting.label)
        rows.append((key, _display_label(label), _addition_display(setting, identifiers)))
    return rows


def _added_line(key: str, label: str, value: str) -> str:
    return f"• **{label}** (`{key}`) = `{_display_value(value)}`"


def _field_name(prefix: str, total_items: int, index: int, count: int) -> str:
    if count == 1:
        return f"{prefix} ({total_items})"
    return f"{prefix} ({index}/{count})"


def _truncate_field(text: str) -> str:
    if len(text) <= FIELD_VALUE_LIMIT:
        return text
    return text[:FIELD_VALUE_LIMIT - 1] + "…"


def _try_pack(items: list[str], prefix: str, total_items: int, max_fields: int,
              budget: int, *, more: str | None = None) -> tuple[list[tuple[str, str]], int] | None:
    """Greedily pack item lines into at most *max_fields* fields within *budget* chars."""
    chunks: list[str] = []
    current = ""
    for line in items:
        line = _truncate_field(line)
        candidate = line if not current else current + "\n" + line
        if len(candidate) <= FIELD_VALUE_LIMIT:
            current = candidate
        else:
            chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    if more:
        available = FIELD_VALUE_LIMIT - len(more) - 1
        if chunks and len(chunks[-1]) <= available:
            chunks[-1] = chunks[-1] + "\n" + more
        else:
            chunks.append(more)
    if not chunks or len(chunks) > max_fields:
        return None
    names = [_field_name(prefix, total_items, index, len(chunks))
             for index in range(1, len(chunks) + 1)]
    used = sum(len(name) + len(value) for name, value in zip(names, chunks))
    if used > budget:
        return None
    return list(zip(names, chunks)), used


def _pack_fields(items: list[str], prefix: str, max_fields: int,
                 budget: int) -> tuple[list[tuple[str, str]], int]:
    """Pack all items when they fit, else as many as remain within the Discord limits.

    Returns the fields and the number of trailing items omitted.
    """
    total = len(items)
    if total == 0:
        return [], 0
    packed = _try_pack(items, prefix, total, max_fields, budget)
    if packed is not None:
        return packed[0], 0
    low, high = 0, total - 1
    best = None
    best_count = 0
    while low <= high:
        count = (low + high) // 2
        more = f"... and {total - count} more"
        result = _try_pack(items[:count], prefix, total, max_fields, budget, more=more)
        if result is not None:
            best, best_count = result[0], count
            low = count + 1
        else:
            high = count - 1
    if best is None:
        return [], total
    return best, total - best_count


def preview_embed(server, target, variant: str, current, previous, incoming,
                  merged_text: str) -> discord.Embed:
    """Embed preview of the merged Config: metadata, changed values and new settings."""
    stamp = incoming.stamps.get("release") if getattr(incoming, "stamps", None) else None
    release = stamp.value if stamp is not None and getattr(stamp, "value", "") else "not stated"
    fixed = [
        ("Server", _truncate_field(str(server.display_name)), True),
        ("Config", _truncate_field(f"{target.filename} ({variant})"), True),
        ("Release", _truncate_field(str(release)), True),
    ]
    embed = discord.Embed(title=EMBED_TITLE)
    for name, value, inline in fixed:
        embed.add_field(name=name, value=value, inline=inline)

    fixed_chars = len(EMBED_TITLE) + len(EMBED_FOOTER) + sum(
        len(name) + len(value) for name, value, _ in fixed)
    budget = max(0, EMBED_CHAR_LIMIT - fixed_chars - 20)
    slots = EMBED_FIELD_LIMIT - len(fixed)
    if previous is not None:
        parsed = configdoc.parse(merged_text)
        added = configimport.additions(previous, parsed)
        changed = _changed_settings(previous, parsed, exclude=added)
        reserve_fields = 1 if added else 0
        reserve_budget = 120 if added else 0
        changed_slots = max(0, slots - reserve_fields)
        changed_budget = max(0, budget - reserve_budget)
        if changed:
            lines = [_changed_line(*item) for item in changed]
            changed_fields, _ = _pack_fields(
                lines, "Changed values", changed_slots, changed_budget)
            if not changed_fields:
                changed_fields = [("Changed values (0)", "No existing values changed")]
        else:
            changed_fields = [("Changed values (0)", "No existing values changed")]
        for name, value in changed_fields:
            embed.add_field(name=name, value=value, inline=False)
        budget = max(0, budget - sum(len(name) + len(value) for name, value in changed_fields))
        slots -= len(changed_fields)
        if added:
            new_rows = _added_settings(previous, parsed, added)
            new_lines = [_added_line(*row) for row in new_rows]
            new_fields, _ = _pack_fields(new_lines, "New settings", slots, budget)
            for name, value in new_fields:
                embed.add_field(name=name, value=value, inline=False)
    embed.set_footer(text=EMBED_FOOTER)
    return embed


async def _delete_message(message) -> None:
    """Delete a message when still present, ignoring Discord API failures."""
    if message is None:
        return
    with suppress(discord.NotFound, discord.Forbidden, discord.HTTPException):
        await message.delete()


class FootholdConfigView(discord.ui.View):
    """Apply / Cancel under an ephemeral Config preview; only the uploader can press.

    A given ``url`` is offered as the admin console link only after Apply succeeded.
    """

    def __init__(self, user_id: int, action, url: str | None = None):
        super().__init__(timeout=CONFIRM_TIMEOUT)
        self.user_id = user_id
        self.action = action
        self.url = url
        self.message = None
        self.decided = False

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
        await interaction.edit_original_response(content=content, embed=None,
                                                 view=_console_link_view(self.url) if ok else None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button):
        if self.decided:
            await self._refuse(interaction)
            return
        self.decided = True
        self.stop()
        await interaction.response.edit_message(content=CANCELLED_SENTENCE, embed=None, view=None)

    async def on_timeout(self) -> None:
        if self.decided:
            return
        self.decided = True
        if self.message is not None:
            with suppress(discord.HTTPException):
                await self.message.edit(content=EXPIRED_SENTENCE, embed=None, view=None)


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
            if current.present and text == current.text:
                await reply(f"{target.filename} for {self.server.display_name} is unchanged.")
                return
        except (ValueError, OSError, RuntimeError) as ex:
            await reply(f"Could not upload {filename}: {ex}")
            return

        url = console_editor_url(self.node, self.server, variant)

        async def action() -> tuple[str, bool]:
            return await self._apply(target, variant, incoming, entry, current, filename)

        view = FootholdConfigView(self.message.author.id, action, url=url)
        embed = preview_embed(self.server, target, variant, current, previous, incoming, text)
        view.message = await reply(embed=embed, view=view)

    async def _review_action(self, interaction: discord.Interaction, attachments) -> None:
        """Defer ephemerally, validate each attachment, then remove the public prompt."""
        await interaction.response.defer(thinking=True, ephemeral=True)
        first = True

        async def reply(content=None, *, embed=None, view=None):
            nonlocal first
            if first:
                first = False
                original = await interaction.original_response()
                if content is not None and embed is not None:
                    await original.edit(content=content, embed=embed, view=view)
                elif content is not None:
                    await original.edit(content=content, view=view)
                elif embed is not None:
                    await original.edit(embed=embed, view=view)
                else:
                    await original.edit(view=view)
                return original
            if content is not None and embed is not None:
                return await interaction.followup.send(
                    content, embed=embed, view=view, ephemeral=True, wait=True)
            if content is not None:
                return await interaction.followup.send(
                    content, view=view, ephemeral=True, wait=True)
            if embed is not None:
                return await interaction.followup.send(
                    embed=embed, view=view, ephemeral=True, wait=True)
            return await interaction.followup.send(
                view=view, ephemeral=True, wait=True)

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
