"""``Tacview.set_option()`` masks password options in the log while writing the real value.

The telemetry and remote-control passwords must reach the Tacview options dict unchanged, but
the INFO line must never carry the plaintext. Non-secret options keep logging their value.
"""
from __future__ import annotations

import logging

import pytest

from extensions.tacview.extension import Tacview


def _make_extension() -> Tacview:
    extension = object.__new__(Tacview)
    extension.server = type('StubServer', (), {'name': 'Test Server'})()
    extension.log = logging.getLogger('tacview.secrets')
    return extension


@pytest.mark.parametrize('name', [
    'tacviewRealTimeTelemetryPassword',
    'tacviewRemoteControlPassword',
])
def test_set_option_masks_password_in_log(name, caplog):
    extension = _make_extension()
    options = {'Tacview': {}}
    secret = 'hunter2-secret'

    with caplog.at_level(logging.INFO, logger='tacview.secrets'):
        assert extension.set_option(options, name, secret) is True

    assert options['Tacview'][name] == secret
    assert secret not in caplog.text
    assert f'Setting ["{name}"] = ***' in caplog.text


def test_set_option_logs_non_secret_value(caplog):
    extension = _make_extension()
    options = {'Tacview': {}}

    with caplog.at_level(logging.INFO, logger='tacview.secrets'):
        assert extension.set_option(options, 'tacviewRealTimeTelemetryPort', '42674') is True

    assert options['Tacview']['tacviewRealTimeTelemetryPort'] == '42674'
    assert 'Setting ["tacviewRealTimeTelemetryPort"] = 42674' in caplog.text
