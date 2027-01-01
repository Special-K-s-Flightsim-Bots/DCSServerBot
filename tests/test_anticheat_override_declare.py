"""Pins for the anticheat capability declaration against an installed Access override."""
from __future__ import annotations

import pytest

from services.webservice import permissions


_TABLES = (
    permissions.CAPABILITIES,
    permissions.SCOPE_GRANTS,
    permissions.BASE_CAPABILITIES,
    permissions.BASE_SCOPE_GRANTS,
    permissions.APPLIED_OVERRIDES,
)


@pytest.fixture
def permission_state():
    saved = [dict(table) for table in _TABLES]
    try:
        yield
    finally:
        for table, snapshot in zip(_TABLES, saved):
            table.clear()
            table.update(snapshot)


def _install_override(capabilities, capability, roles, scope_grants):
    candidate = {
        name: (permissions.roles_for_capability(name), permissions.scope_grants(name))
        for name in permissions.declared_capabilities()
    }
    candidate[capability] = (tuple(roles), bool(scope_grants))
    permissions.apply_role_overrides(candidate)


def test_decide_role_names_survives_an_override_with_the_same_roles_and_scope_grants(permission_state):
    from plugins.anticheat import discord_buttons, webui

    webui.declare()
    _install_override(None, webui.CAPABILITY_VIEW, webui.PAGE_ROLES, True)

    assert discord_buttons.decide_role_names() == webui.PAGE_ROLES
    assert permissions.scope_grants(webui.CAPABILITY_VIEW) is True


def test_decide_role_names_survives_an_override_with_different_roles(permission_state):
    from plugins.anticheat import discord_buttons, webui

    webui.declare()
    _install_override(None, webui.CAPABILITY_DECIDE, ("Admin",), True)

    assert discord_buttons.decide_role_names() == ("Admin",)
    assert permissions.roles_for_capability(webui.CAPABILITY_DECIDE) == ("Admin",)
    assert permissions.scope_grants(webui.CAPABILITY_DECIDE) is True


def test_declare_still_declares_when_nothing_declared_the_capability_yet(permission_state):
    from plugins.anticheat import discord_buttons, webui

    for table in _TABLES:
        table.pop(webui.CAPABILITY_VIEW, None)
        table.pop(webui.CAPABILITY_DECIDE, None)

    webui.declare()

    assert permissions.base_declaration(webui.CAPABILITY_VIEW) == (webui.PAGE_ROLES, False)
    assert permissions.base_declaration(webui.CAPABILITY_DECIDE) == (webui.PAGE_ROLES, False)
    assert discord_buttons.decide_role_names() == webui.PAGE_ROLES
