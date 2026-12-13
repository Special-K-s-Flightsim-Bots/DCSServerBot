"""The healthcheck panel's Cancel button dismisses the message instead of only deferring.

The panel is ephemeral at both call sites (``/healthcheck`` and ``/discord healthcheck``), so the
button has to remove it; a bare ``defer()`` leaves the same pixels on screen while the view stops,
which reads as "the button does nothing". The pins drive the real callbacks with a fake interaction
that records every response method it was answered with.

``discord.ui.View`` binds its stop future to the running loop it is built in, so every scenario
builds its view inside the coroutine — that is how the bot builds it too.

The ``Fix Permissions`` button is the control: it still opens its modal, untouched.
"""
from __future__ import annotations

import asyncio
import types

from plugins.discord import views


# --------------------------------------------------------------------------- fakes

class _FakeMessage:
    def __init__(self, ephemeral: bool):
        self.flags = types.SimpleNamespace(ephemeral=ephemeral)


class _FakeResponse:
    """Every answer a button interaction can give, recorded by name."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def defer(self, **kwargs) -> None:
        self.calls.append(("defer", kwargs))

    async def edit_message(self, **kwargs) -> None:
        self.calls.append(("edit_message", kwargs))

    async def send_modal(self, modal, **kwargs) -> None:
        self.calls.append(("send_modal", {"modal": modal, **kwargs}))


class _FakeInteraction:
    """A button interaction: its response object plus the follow-up helpers it may call."""

    def __init__(self, ephemeral: bool = True):
        self.response = _FakeResponse()
        self.after_response: list[tuple[str, dict]] = []
        self.message = _FakeMessage(ephemeral)

    async def delete_original_response(self) -> None:
        self.after_response.append(("delete_original_response", {}))

    async def edit_original_response(self, **kwargs) -> None:
        self.after_response.append(("edit_original_response", kwargs))

    @property
    def verbs(self) -> list[str]:
        return [name for name, _ in self.response.calls] + [name for name, _ in self.after_response]


def _view() -> views.HealthcheckView:
    return views.HealthcheckView([], [])


async def _press_cancel(interaction: _FakeInteraction) -> views.HealthcheckView:
    view = _view()
    await view.cancel.callback(interaction)
    return view


async def _press_fix(interaction: _FakeInteraction) -> views.HealthcheckView:
    view = _view()
    await view.fix.callback(interaction)
    return view


# --------------------------------------------------------------------------- pins

def test_cancel_removes_the_ephemeral_panel():
    """An ephemeral panel is deleted, and the reader sees it gone."""
    interaction = _FakeInteraction(ephemeral=True)

    asyncio.run(_press_cancel(interaction))

    assert "delete_original_response" in interaction.verbs, \
        f"the panel was not removed; answered with {interaction.verbs!r}"


def test_cancel_does_not_only_defer():
    """The pin fails if the only answer to the press was ``defer``."""
    interaction = _FakeInteraction(ephemeral=True)

    asyncio.run(_press_cancel(interaction))

    assert set(interaction.verbs) != {"defer"}, \
        "Cancel still answers with defer() only, so the panel stays on screen"
    assert any(verb in {"delete_original_response", "edit_original_response", "edit_message"}
               for verb in interaction.verbs), interaction.verbs


def test_cancel_strips_buttons_where_deletion_is_unavailable():
    """A non-ephemeral message has no deletable original response, so its view is dropped."""
    interaction = _FakeInteraction(ephemeral=False)

    asyncio.run(_press_cancel(interaction))

    verb, kwargs = interaction.response.calls[0]
    assert verb == "edit_message", f"expected an edit, answered with {interaction.verbs!r}"
    assert kwargs.get("view") is None, f"the view survived the dismissal: {kwargs!r}"


def test_cancel_stops_the_view_so_healthcheck_stops_waiting():
    """/healthcheck awaits view.wait(); the press must finish the view."""
    interaction = _FakeInteraction(ephemeral=True)

    async def press_and_wait() -> views.HealthcheckView:
        view = _view()
        waiter = asyncio.create_task(view.wait())
        await view.cancel.callback(interaction)
        await asyncio.wait_for(waiter, timeout=1)
        return view

    view = asyncio.run(press_and_wait())
    assert view.is_finished()


def test_cancel_keeps_the_labels():
    """The labels are the owner's wording; the fix does not rename anything."""
    view = _view()
    assert view.fix.label == "Fix Permissions"
    assert view.cancel.label == "Cancel"


def test_fix_permissions_still_opens_its_modal(monkeypatch):
    """CONTROL: the other button still sends its modal and then stops the view."""

    async def _no_wait(self) -> None:
        return None

    monkeypatch.setattr(views.HealthCheckModal, "wait", _no_wait)

    async def press_and_wait() -> tuple[views.HealthcheckView, _FakeInteraction]:
        interaction = _FakeInteraction(ephemeral=True)
        view = _view()
        waiter = asyncio.create_task(view.wait())
        await view.fix.callback(interaction)
        await asyncio.wait_for(waiter, timeout=1)
        return view, interaction

    view, interaction = asyncio.run(press_and_wait())

    assert [name for name, _ in interaction.response.calls] == ["send_modal"]
    modal = interaction.response.calls[0][1]["modal"]
    assert isinstance(modal, views.HealthCheckModal)
    assert modal.title == "Are you sure?"
    assert view.is_finished()
