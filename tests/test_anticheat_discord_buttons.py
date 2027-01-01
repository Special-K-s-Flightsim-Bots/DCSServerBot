"""Pins for the anticheat alert buttons, their custom ids and the interaction listener."""
from __future__ import annotations

import logging
import sys
import types

import pytest

import discord

from plugins.anticheat import discord_buttons, writes
from plugins.anticheat import commands as commands_mod

FLAG_ID = 77
UCID = "ucid-1"


# ------------------------------------------------------------------ open_flag ids


class _Cursor:
    def __init__(self, pool):
        self.pool = pool
        self.last = ""

    async def execute(self, sql, params=None):
        self.last = " ".join(str(sql).split())
        self.statements.append((self.last, tuple(params or ())))

    async def fetchone(self):
        if self.last.startswith("UPDATE ac_flags"):
            return self.pool.update_row
        if self.last.startswith("INSERT INTO ac_flags"):
            return self.pool.insert_row
        return None

    @property
    def statements(self):
        return self.pool.statements

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Connection:
    def __init__(self, pool):
        self.pool = pool

    def cursor(self):
        return _Cursor(self.pool)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FlagPool:
    def __init__(self, update_row=None, insert_row=None):
        self.update_row = update_row
        self.insert_row = insert_row
        self.statements: list[tuple[str, tuple]] = []

    def connection(self):
        return _Connection(self)


@pytest.mark.asyncio
async def test_open_flag_returns_the_existing_id_on_the_update_path():
    pool = _FlagPool(update_row=(77,))
    flag_id = await writes.open_flag(pool, UCID, 5, "critical", 1.0, "detail")

    assert flag_id == FLAG_ID
    assert pool.statements[0][0].startswith("UPDATE ac_flags")
    assert "RETURNING id" in pool.statements[0][0]
    assert not any(stmt.startswith("INSERT INTO ac_flags") for stmt, _ in pool.statements)


@pytest.mark.asyncio
async def test_open_flag_returns_the_new_id_on_the_insert_path():
    pool = _FlagPool(update_row=None, insert_row=(88,))
    flag_id = await writes.open_flag(pool, UCID, 5, "statistical", 0.25, "detail")

    assert flag_id == 88
    insert = [stmt for stmt, _ in pool.statements if stmt.startswith("INSERT INTO ac_flags")]
    assert len(insert) == 1
    assert "RETURNING id" in insert[0]


# ------------------------------------------------------------------ custom ids


def test_custom_ids_round_trip_through_the_parser():
    assert discord_buttons.parse_custom_id(discord_buttons.dismiss_id(FLAG_ID)) == (
        "dismiss", FLAG_ID, "")
    assert discord_buttons.parse_custom_id(discord_buttons.watch_id(FLAG_ID, UCID)) == (
        "watch", FLAG_ID, UCID)
    assert discord_buttons.parse_custom_id(discord_buttons.ban_id(FLAG_ID, UCID)) == (
        "ban", FLAG_ID, UCID)


@pytest.mark.parametrize("custom_id", [
    "unban_U1|SRS-1", "ac:dismiss:x", "ac:watch:1", "ac:watch:1:", "ac:ban:abc:U1",
    "", None,
])
def test_foreign_or_malformed_custom_ids_are_ignored(custom_id):
    assert discord_buttons.parse_custom_id(custom_id) is None


def test_the_action_view_carries_no_buttons_without_a_flag_or_ucid():
    assert discord_buttons.finding_actions_view(None, UCID) is None
    assert discord_buttons.finding_actions_view(FLAG_ID, "") is None


def test_the_action_view_buttons_carry_the_expected_ids_labels_and_styles():
    view = discord_buttons.finding_actions_view(FLAG_ID, UCID)

    assert view.timeout is None
    assert [item.custom_id for item in view.children] == [
        f"ac:dismiss:{FLAG_ID}", f"ac:watch:{FLAG_ID}:{UCID}", f"ac:ban:{FLAG_ID}:{UCID}"]
    assert [item.label for item in view.children] == ["Dismiss", "Watch", "Ban"]
    assert [item.style for item in view.children] == [
        discord.ButtonStyle.secondary, discord.ButtonStyle.primary, discord.ButtonStyle.danger]


def test_the_decide_role_names_come_from_the_console_capability():
    from services.webservice import permissions
    from plugins.anticheat import webui

    webui.declare()

    assert discord_buttons.decide_role_names() == permissions.roles_for_capability(
        webui.CAPABILITY_DECIDE)
    assert discord_buttons.decide_role_names() == webui.PAGE_ROLES


# ------------------------------------------------------------------ interaction listener


class _Response:
    def __init__(self):
        self.messages: list[tuple] = []
        self.modal = None
        self.done = False
        self.deferred = False

    async def send_message(self, content=None, ephemeral=False, **kwargs):
        self.messages.append((content, ephemeral))
        self.done = True

    async def send_modal(self, modal):
        self.modal = modal
        self.done = True

    async def defer(self):
        self.deferred = True
        self.done = True

    def is_done(self):
        return self.done


class _Message:
    def __init__(self, components=None):
        self.edits: list[dict] = []
        if components is not None:
            self.components = components

    async def edit(self, **kwargs):
        self.edits.append(kwargs)


class _Interaction:
    def __init__(self, custom_id: str | None, *, roles=(), interaction_type=None,
                 message=None):
        if interaction_type is None:
            interaction_type = discord.InteractionType.component
        self.type = interaction_type
        self.data = {} if custom_id is None else {"custom_id": custom_id}
        self.user = types.SimpleNamespace(display_name="Reviewer", roles=set(roles))
        self.response = _Response()
        self.message = message


class _StatusCursor:
    def __init__(self, pool):
        self.pool = pool
        self.last = ""

    async def execute(self, sql, params=None):
        self.last = " ".join(str(sql).split())

    async def fetchone(self):
        if self.last.startswith("SELECT status FROM ac_flags"):
            return {"status": self.pool.status} if self.pool.status else None
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _StatusPool:
    def __init__(self, status="open"):
        self.status = status

    def connection(self):
        pool = self

        class _Conn:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def cursor(self, row_factory=None):
                return _StatusCursor(pool)

        return _Conn()


def _cog(roles: dict, status="open"):
    cog = types.SimpleNamespace(bot=types.SimpleNamespace(roles=roles),
                                apool=_StatusPool(status))
    cog._can_decide = types.MethodType(commands_mod.Anticheat._can_decide, cog)
    cog._finding_open = types.MethodType(commands_mod.Anticheat._finding_open, cog)
    cog.on_interaction = types.MethodType(commands_mod.Anticheat.on_interaction, cog)
    return cog


@pytest.fixture
def wired(monkeypatch):
    monkeypatch.setattr(discord_buttons, "decide_role_names",
                        lambda: ("Admin", "DCS Admin"))
    monkeypatch.setattr(
        commands_mod.utils, "check_roles",
        lambda roles, member=None: member is not None and bool(set(roles) & member.roles))
    return _cog({"Admin": ["Admin"], "DCS Admin": ["DCS Admin"]})


@pytest.mark.asyncio
async def test_a_user_without_the_decide_role_gets_an_ephemeral_refusal_and_no_modal(wired):
    interaction = _Interaction(discord_buttons.dismiss_id(FLAG_ID), roles=("Player",))

    await wired.on_interaction(interaction)

    assert interaction.response.modal is None
    assert len(interaction.response.messages) == 1
    content, ephemeral = interaction.response.messages[0]
    assert ephemeral is True
    assert "not allowed" in content.lower()


@pytest.mark.asyncio
async def test_a_foreign_component_interaction_is_ignored(wired):
    interaction = _Interaction("unban_U1|SRS-1", roles=("Admin",))

    await wired.on_interaction(interaction)

    assert interaction.response.modal is None
    assert interaction.response.messages == []


@pytest.mark.asyncio
async def test_a_dismiss_press_opens_the_dismiss_modal(wired):
    interaction = _Interaction(discord_buttons.dismiss_id(FLAG_ID), roles=("DCS Admin",))

    await wired.on_interaction(interaction)

    modal = interaction.response.modal
    assert isinstance(modal, discord_buttons.DismissModal)
    assert modal.flag_id == FLAG_ID
    assert modal.title == "Decision"
    assert modal.note.required is False
    assert modal.note.label == "Note"


@pytest.mark.asyncio
async def test_a_watch_press_opens_the_watch_modal_with_the_ucid(wired):
    interaction = _Interaction(discord_buttons.watch_id(FLAG_ID, UCID), roles=("Admin",))

    await wired.on_interaction(interaction)

    modal = interaction.response.modal
    assert modal is not None
    assert modal.ucid == UCID
    assert modal.title == "Watch Details"
    assert modal.reason.label == "Reason"


@pytest.mark.asyncio
async def test_a_ban_press_opens_the_mission_ban_modal(wired):
    interaction = _Interaction(discord_buttons.ban_id(FLAG_ID, UCID), roles=("Admin",))

    await wired.on_interaction(interaction)

    modal = interaction.response.modal
    assert modal is not None
    assert modal.ucid == UCID
    assert modal.title == "Ban Details"


def _patch_action(monkeypatch, result):
    calls: list[tuple] = []

    async def fake_call_action(qualname, ctx, /, **params):
        calls.append((qualname, ctx, params))
        return result

    monkeypatch.setattr(discord_buttons, "call_action", fake_call_action)
    monkeypatch.setattr(
        discord_buttons, "ActionContext",
        types.SimpleNamespace(from_interaction=lambda interaction: "ctx"))
    return calls


@pytest.mark.asyncio
async def test_dismiss_submit_records_the_decision_with_the_note_and_removes_buttons(monkeypatch):
    calls = _patch_action(monkeypatch, types.SimpleNamespace(
        success=True, message="Finding 77 was dismissed."))
    modal = discord_buttons.DismissModal(FLAG_ID)
    modal.note._value = "checked the replay"
    message = _Message()
    interaction = _Interaction(None, message=message, interaction_type=discord.InteractionType.modal_submit)

    await modal.on_submit(interaction)

    assert calls == [("anticheat_decide", "ctx", {
        "flag_id": FLAG_ID, "decision": "dismiss", "note": "checked the replay",
        "actor": "Reviewer"})]
    assert interaction.response.messages == [("Finding 77 was dismissed.", True)]
    assert message.edits == [{"view": None}]


@pytest.mark.asyncio
async def test_a_refused_decision_replies_with_the_action_text_and_keeps_the_buttons(monkeypatch):
    _patch_action(monkeypatch, types.SimpleNamespace(
        success=False, message="Watch needs a reason: the finding or a note.",
        data={}))
    modal = discord_buttons.DismissModal(FLAG_ID)
    message = _Message()
    interaction = _Interaction(None, message=message, interaction_type=discord.InteractionType.modal_submit)

    await modal.on_submit(interaction)

    assert interaction.response.messages == [
        ("Watch needs a reason: the finding or a note.", True)]
    assert message.edits == []


@pytest.mark.asyncio
async def test_a_dismiss_press_on_an_already_dismissed_finding_removes_the_buttons(monkeypatch):
    wired = _cog({"Admin": ["Admin"], "DCS Admin": ["DCS Admin"]}, status="dismiss")
    monkeypatch.setattr(discord_buttons, "decide_role_names",
                        lambda: ("Admin", "DCS Admin"))
    monkeypatch.setattr(
        commands_mod.utils, "check_roles",
        lambda roles, member=None: member is not None and bool(set(roles) & member.roles))
    message = _Message(components=[object()])
    interaction = _Interaction(discord_buttons.dismiss_id(FLAG_ID), roles=("DCS Admin",),
                               message=message)

    await wired.on_interaction(interaction)

    assert interaction.response.modal is None
    assert interaction.response.messages == []
    assert interaction.response.deferred is True
    assert message.edits == [{"view": None}]


@pytest.mark.asyncio
async def test_a_watch_press_after_confirm_removes_the_buttons(monkeypatch):
    wired = _cog({"Admin": ["Admin"], "DCS Admin": ["DCS Admin"]}, status="confirm")
    monkeypatch.setattr(discord_buttons, "decide_role_names",
                        lambda: ("Admin", "DCS Admin"))
    monkeypatch.setattr(
        commands_mod.utils, "check_roles",
        lambda roles, member=None: member is not None and bool(set(roles) & member.roles))
    message = _Message(components=[object()])
    interaction = _Interaction(discord_buttons.watch_id(FLAG_ID, UCID), roles=("Admin",),
                               message=message)

    await wired.on_interaction(interaction)

    assert interaction.response.modal is None
    assert interaction.response.messages == []
    assert interaction.response.deferred is True
    assert message.edits == [{"view": None}]


@pytest.mark.asyncio
async def test_a_press_on_an_alert_without_a_view_leaves_the_message_untouched(monkeypatch):
    wired = _cog({"Admin": ["Admin"], "DCS Admin": ["DCS Admin"]}, status="dismiss")
    monkeypatch.setattr(discord_buttons, "decide_role_names",
                        lambda: ("Admin", "DCS Admin"))
    monkeypatch.setattr(
        commands_mod.utils, "check_roles",
        lambda roles, member=None: member is not None and bool(set(roles) & member.roles))
    message = _Message(components=[])
    interaction = _Interaction(discord_buttons.dismiss_id(FLAG_ID), roles=("DCS Admin",),
                               message=message)

    await wired.on_interaction(interaction)

    assert interaction.response.modal is None
    assert interaction.response.messages == []
    assert message.edits == []


@pytest.mark.asyncio
async def test_a_modal_submit_on_a_finding_decided_meanwhile_removes_buttons_silently(monkeypatch):
    _patch_action(monkeypatch, types.SimpleNamespace(
        success=False, message="Finding 77 is already dismiss.",
        data={"reason": "not_open", "status": "dismiss"}))
    modal = discord_buttons.DismissModal(FLAG_ID)
    message = _Message(components=[object()])
    interaction = _Interaction(None, message=message, interaction_type=discord.InteractionType.modal_submit)

    await modal.on_submit(interaction)

    assert interaction.response.messages == []
    assert interaction.response.deferred is True
    assert message.edits == [{"view": None}]


@pytest.mark.asyncio
async def test_watch_submit_records_a_watch_decision_with_the_reason(monkeypatch):
    calls = _patch_action(monkeypatch, types.SimpleNamespace(
        success=True, message="Finding 77 is on watch; the player was added to the watchlist."))
    from plugins.mission.views import WatchModal
    modal = discord_buttons.watch_modal(FLAG_ID, UCID)
    assert isinstance(modal, WatchModal)
    modal.reason._value = "suspected aimbot"
    message = _Message()
    interaction = _Interaction(None, message=message, interaction_type=discord.InteractionType.modal_submit)

    await modal.on_submit(interaction)

    assert calls == [("anticheat_decide", "ctx", {
        "flag_id": FLAG_ID, "decision": "watch", "note": "suspected aimbot",
        "actor": "Reviewer"})]
    assert interaction.response.messages == [
        ("Finding 77 is on watch; the player was added to the watchlist.", True)]
    assert message.edits == [{"view": None}]


def test_the_watch_modal_falls_back_to_a_reason_only_form_without_the_mission_plugin(monkeypatch):
    monkeypatch.setitem(sys.modules, "plugins.mission.views", None)

    modal = discord_buttons.watch_modal(FLAG_ID, UCID)

    assert isinstance(modal, discord_buttons.WatchDecisionModal)
    assert modal.title == "Watch Details"
    assert modal.reason.label == "Reason"
    assert modal.reason.required is True


def test_the_ban_modal_returns_none_without_the_mission_plugin(monkeypatch):
    monkeypatch.setitem(sys.modules, "plugins.mission.views", None)

    assert discord_buttons.ban_modal(UCID) is None
