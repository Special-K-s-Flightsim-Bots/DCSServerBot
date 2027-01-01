"""Pins for the runtime capability declaration of the plugin pages against an override."""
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


def _install_override(capability, roles, scope_grants):
    candidate = {
        name: (permissions.roles_for_capability(name), permissions.scope_grants(name))
        for name in permissions.declared_capabilities()
    }
    candidate[capability] = (tuple(roles), bool(scope_grants))
    permissions.apply_role_overrides(candidate)


@pytest.mark.parametrize("module_name,capability_attr", [
    ("plugins.foothold.webui", "CAPABILITY_VIEW"),
    ("plugins.tickets.webui", "CAPABILITY_VIEW"),
])
def test_declare_leaves_an_installed_override_untouched(permission_state, module_name, capability_attr):
    module = __import__(module_name, fromlist=["declare"])
    capability = getattr(module, capability_attr)

    module.declare()
    effective = permissions.roles_for_capability(capability)
    _install_override(capability, effective, not permissions.scope_grants(capability))

    module.declare()

    assert permissions.roles_for_capability(capability) == effective
    assert permissions.scope_grants(capability) is not permissions.base_declaration(capability)[1]
