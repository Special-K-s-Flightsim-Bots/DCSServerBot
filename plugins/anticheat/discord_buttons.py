"""Persistent Discord controls for anticheat finding alerts.

The alert buttons carry stable custom ids parsed by an ``on_interaction`` listener, so a finding
alert keeps working after a bot restart. A press opens a modal; the modal forwards the decision to
the ``anticheat_decide`` action, which owns every write and refusal.
"""
from __future__ import annotations

import logging

import discord

from core import get_translation
from core.actions import ActionContext, call_action

from .actions import STALE_REFUSAL

_ = get_translation(__name__.split('.')[1])
log = logging.getLogger(__name__)

DISMISS_PREFIX = "ac:dismiss:"
WATCH_PREFIX = "ac:watch:"
BAN_PREFIX = "ac:ban:"
DECIDE_ACTION = "anticheat_decide"
NOTE_LIMIT = 4000
REASON_LIMIT = 80


def dismiss_id(flag_id: int) -> str:
    return f"{DISMISS_PREFIX}{flag_id}"


def watch_id(flag_id: int, ucid: str) -> str:
    return f"{WATCH_PREFIX}{flag_id}:{ucid}"


def ban_id(flag_id: int, ucid: str) -> str:
    return f"{BAN_PREFIX}{flag_id}:{ucid}"


def parse_custom_id(custom_id: str) -> tuple[str, int, str] | None:
    """Parse a finding button id into ``(action, flag_id, ucid)``; None for anything else."""
    if not isinstance(custom_id, str):
        return None
    for prefix, action in ((DISMISS_PREFIX, "dismiss"), (WATCH_PREFIX, "watch"),
                           (BAN_PREFIX, "ban")):
        if not custom_id.startswith(prefix):
            continue
        rest = custom_id[len(prefix):]
        if action == "dismiss":
            flag_text, _, ucid = rest.partition(":")
        else:
            flag_text, sep, ucid = rest.partition(":")
            if not sep or not ucid:
                return None
        try:
            flag_id = int(flag_text)
        except ValueError:
            return None
        return action, flag_id, ucid
    return None


async def _noop(interaction: discord.Interaction) -> None:
    return None


def finding_actions_view(flag_id: int | None, ucid: str | None) -> discord.ui.View | None:
    """The Dismiss/Watch/Ban row for one finding alert, or None when there is no finding to act on."""
    if flag_id is None or not ucid:
        return None
    view = discord.ui.View(timeout=None)
    buttons = (
        (ButtonLabel.DISMISS, dismiss_id(flag_id), discord.ButtonStyle.secondary),
        (ButtonLabel.WATCH, watch_id(flag_id, ucid), discord.ButtonStyle.primary),
        (ButtonLabel.BAN, ban_id(flag_id, ucid), discord.ButtonStyle.danger),
    )
    for label, custom_id, style in buttons:
        button = discord.ui.Button(label=_(label), style=style, custom_id=custom_id)
        button.callback = _noop
        view.add_item(button)
    return view


class ButtonLabel:
    DISMISS = "Dismiss"
    WATCH = "Watch"
    BAN = "Ban"


async def _clear_buttons(interaction: discord.Interaction) -> None:
    message = getattr(interaction, "message", None)
    if message is None:
        return
    components = getattr(message, "components", None)
    if components is not None and not components:
        return
    try:
        await message.edit(view=None)
    except Exception:
        log.exception("Anticheat: could not remove the action buttons from the alert")


async def _acknowledge(interaction: discord.Interaction) -> None:
    """Acknowledge an unanswered interaction without sending any reply."""
    response = getattr(interaction, "response", None)
    if response is None or response.is_done():
        return
    try:
        await response.defer()
    except Exception:
        log.exception("Anticheat: could not acknowledge the alert interaction")


async def remove_alert_buttons(interaction: discord.Interaction) -> None:
    """Settle a click on an alert whose finding is no longer open: no reply, buttons gone."""
    await _acknowledge(interaction)
    await _clear_buttons(interaction)


def _is_stale(result) -> bool:
    data = getattr(result, "data", None)
    return isinstance(data, dict) and data.get("reason") == STALE_REFUSAL


async def _reply(interaction: discord.Interaction, result) -> None:
    if not getattr(result, "success", False) and _is_stale(result):
        await remove_alert_buttons(interaction)
        return
    message = getattr(result, "message", "") or _("The decision could not be recorded.")
    await interaction.response.send_message(message, ephemeral=True)
    if getattr(result, "success", False):
        await _clear_buttons(interaction)


async def _submit_decision(interaction: discord.Interaction, flag_id: int, decision: str,
                           note: str) -> None:
    try:
        ctx = ActionContext.from_interaction(interaction)
        result = await call_action(
            DECIDE_ACTION, ctx, flag_id=flag_id, decision=decision, note=note,
            actor=interaction.user.display_name)
    except Exception:
        log.exception("Anticheat: the %s decision on finding %s failed", decision, flag_id)
        await interaction.response.send_message(_("The decision could not be recorded."),
                                                ephemeral=True)
        return
    await _reply(interaction, result)


class DismissModal(discord.ui.Modal):
    note = discord.ui.TextInput(label=_("Note"), required=False, max_length=NOTE_LIMIT,
                                style=discord.TextStyle.paragraph)

    def __init__(self, flag_id: int):
        super().__init__(title=_("Decision"), custom_id=f"ac:dismiss_modal:{flag_id}")
        self.flag_id = flag_id

    async def on_submit(self, interaction: discord.Interaction):
        await _submit_decision(interaction, self.flag_id, "dismiss", self.note.value or "")


class WatchDecisionModal(discord.ui.Modal):
    reason = discord.ui.TextInput(label=_("Reason"), required=True, max_length=REASON_LIMIT)

    def __init__(self, flag_id: int):
        super().__init__(title=_("Watch Details"), custom_id=f"ac:watch_modal:{flag_id}")
        self.flag_id = flag_id

    async def on_submit(self, interaction: discord.Interaction):
        await _submit_decision(interaction, self.flag_id, "watch", self.reason.value or "")


def watch_modal(flag_id: int, ucid: str) -> discord.ui.Modal:
    """The mission plugin's watch reason form when available, else the local reason form."""
    try:
        from plugins.mission.views import WatchModal
    except Exception:
        return WatchDecisionModal(flag_id)
    modal = WatchModal(ucid)
    modal.flag_id = flag_id

    async def on_submit(interaction: discord.Interaction, _modal=modal, _flag_id=flag_id):
        await _submit_decision(interaction, _flag_id, "watch", _modal.reason.value or "")

    modal.on_submit = on_submit
    return modal


def ban_modal(ucid: str) -> discord.ui.Modal | None:
    """The mission plugin's usual ban form, or None when the plugin is unavailable."""
    try:
        from plugins.mission.views import BanModal
    except Exception:
        return None
    return BanModal(ucid)


def decide_role_names() -> tuple[str, ...]:
    """The role names the console's decide capability requires."""
    from services.webservice import permissions
    from . import webui
    webui.declare()
    return permissions.roles_for_capability(webui.CAPABILITY_DECIDE) or ()
