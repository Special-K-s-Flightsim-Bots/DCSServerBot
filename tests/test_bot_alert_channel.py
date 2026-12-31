"""Pins for the optional ``channel`` keyword of ``BotService.alert``.

A given channel id wins when it resolves; an unknown id logs a warning and falls back to the
server's admin channel, then the audit channel. ``channel=None`` keeps the admin/audit order
the alert always had.
"""
from __future__ import annotations

import logging

import pytest

from services.bot import BotService

TARGET_ID = 42
AUDIT_ID = 7


class _Channel:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


class _Bot:
    def __init__(self, channels: dict[int, _Channel] | None = None, admin: _Channel | None = None):
        self.channels = channels or {}
        self.admin = admin
        self.resolved: list[int] = []
        self.admin_calls: list = []
        self.locals = {"channels": {"audit": AUDIT_ID}}

    def mention_admin(self, server=None) -> str:
        return "@admin"

    def get_admin_channel(self, server=None):
        self.admin_calls.append(server)
        return self.admin

    def get_channel(self, cid):
        self.resolved.append(cid)
        return self.channels.get(cid)


def _service(bot: _Bot) -> BotService:
    service = object.__new__(BotService)
    service.bot = bot  # type: ignore[assignment]
    service.log = logging.getLogger("tests.bot_alert_channel")
    return service


@pytest.mark.asyncio
async def test_a_resolving_channel_receives_the_alert_instead_of_the_admin_channel():
    target, admin = _Channel(), _Channel()
    bot = _Bot(channels={TARGET_ID: target}, admin=admin)

    assert await _service(bot).alert(title="t", message="m", channel=TARGET_ID) is True

    assert len(target.sent) == 1
    assert admin.sent == [], "the configured channel wins over the admin channel"
    assert bot.admin_calls == []
    assert target.sent[0]["content"] == "@admin", "the mention behaviour is unchanged"


@pytest.mark.asyncio
async def test_an_unknown_channel_id_warns_and_falls_back_to_the_admin_channel(caplog):
    admin = _Channel()
    bot = _Bot(admin=admin)

    with caplog.at_level(logging.WARNING, logger="tests.bot_alert_channel"):
        assert await _service(bot).alert(title="t", message="m", channel=999) is True

    assert len(admin.sent) == 1, "an alert must not be lost to a bad channel id"
    assert any("999" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_an_unknown_channel_id_falls_back_to_the_audit_channel_without_an_admin_channel():
    audit = _Channel()
    bot = _Bot(channels={AUDIT_ID: audit}, admin=None)

    assert await _service(bot).alert(title="t", message="m", channel=999) is True

    assert len(audit.sent) == 1
    assert AUDIT_ID in bot.resolved


@pytest.mark.asyncio
async def test_an_unknown_channel_id_without_any_fallback_returns_false(caplog):
    bot = _Bot(admin=None)

    with caplog.at_level(logging.CRITICAL, logger="tests.bot_alert_channel"):
        assert await _service(bot).alert(title="t", message="m", channel=999) is False
    assert any("t: m" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_channel_none_still_resolves_the_admin_channel():
    admin = _Channel()
    bot = _Bot(channels={TARGET_ID: _Channel()}, admin=admin)

    assert await _service(bot).alert(title="t", message="m") is True

    assert len(admin.sent) == 1
    assert TARGET_ID not in bot.resolved, "no configured channel is looked up when none is given"


@pytest.mark.asyncio
async def test_channel_none_still_falls_back_to_the_audit_channel():
    audit = _Channel()
    bot = _Bot(channels={AUDIT_ID: audit}, admin=None)

    assert await _service(bot).alert(title="t", message="m", channel=None) is True

    assert len(audit.sent) == 1


@pytest.mark.asyncio
async def test_channel_none_without_any_channel_returns_false():
    bot = _Bot(admin=None)
    assert await _service(bot).alert(title="t", message="m", channel=None) is False
    assert bot.admin_calls != [], "channel=None keeps the existing lookup order"


@pytest.mark.asyncio
async def test_alert_passes_a_view_to_the_target_send():
    target = _Channel()
    bot = _Bot(channels={TARGET_ID: target})
    view = object()

    assert await _service(bot).alert(title="t", message="m", channel=TARGET_ID, view=view) is True

    assert target.sent[0]["view"] is view


@pytest.mark.asyncio
async def test_alert_without_a_view_sends_view_none():
    target = _Channel()
    bot = _Bot(channels={TARGET_ID: target})

    assert await _service(bot).alert(title="t", message="m", channel=TARGET_ID) is True

    assert target.sent[0]["view"] is None
