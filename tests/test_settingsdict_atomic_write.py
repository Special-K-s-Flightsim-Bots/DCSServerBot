"""``SettingsDict.write_file()`` writes atomically, keeps a ``.bak``, and raises on failure.

The writer is the only path that writes ``serverSettings.lua`` (console Save, server rename, the
mission list, the start-time ``_prepare``). Pinned here: the replacement is a same-directory temp
file plus ``os.replace`` (never a truncating in-place copy), the target's mode survives the swap,
the previous file is kept as ``<name>.bak``, and any failure leaves the target byte-identical and
propagates to the caller. The empty-dict refusal and the YAML path stay as they were.
"""
from __future__ import annotations

import logging
import os

import pytest

import core.utils.helper as helper_module
from core.utils.helper import SettingsDict
from core.utils.yaml_helper import new_yaml

ROOT = "cfg"
LUA_NAME = "serverSettings.lua"
YAML_NAME = "settings.yaml"
OLD_LUA = b'cfg = {\n\t["maxPlayers"] = 16,\n}\n'


class StubObject:
    """The slice of a ``DataObject`` the ``SettingsDict`` constructor reads: ``log``."""

    def __init__(self):
        self.log = logging.getLogger("test.settingsdict")


def make_settings(path) -> SettingsDict:
    return SettingsDict(StubObject(), str(path), ROOT)


def set_direct(settings: SettingsDict, **values) -> None:
    """Assign without the ``__setitem__`` side effects (write+bus), so only ``write_file`` runs."""
    for key, value in values.items():
        dict.__setitem__(settings, key, value)


def expected_lua(settings: SettingsDict) -> str:
    return f"{ROOT} = " + helper_module.luadata.serialize(dict(settings), indent="\t", indent_level=0)


def leftover_temp_files(directory) -> list[str]:
    return [name for name in os.listdir(directory) if name.endswith(".tmp")]


def test_normal_write_is_atomic_keeps_mode_and_keeps_a_bak(tmp_path):
    target = tmp_path / LUA_NAME
    target.write_bytes(OLD_LUA)
    os.chmod(target, 0o644)

    settings = make_settings(target)
    set_direct(settings, maxPlayers=24)
    settings.write_file()

    assert target.read_text(encoding="utf-8") == expected_lua(settings)
    if os.name != "nt":          # Windows has no POSIX mode bits to preserve
        assert (os.stat(target).st_mode & 0o777) == 0o644, "the target's mode survives the swap"
    assert leftover_temp_files(tmp_path) == []
    assert sorted(os.listdir(tmp_path)) == [LUA_NAME, LUA_NAME + ".bak"]
    assert (tmp_path / (LUA_NAME + ".bak")).read_bytes() == OLD_LUA


def test_first_write_creates_the_file_without_a_bak(tmp_path):
    target = tmp_path / LUA_NAME
    settings = make_settings(target)
    set_direct(settings, maxPlayers=16)
    settings.write_file()

    assert target.exists()
    assert target.read_text(encoding="utf-8") == expected_lua(settings)
    assert not (tmp_path / (LUA_NAME + ".bak")).exists()
    assert leftover_temp_files(tmp_path) == []


def test_a_failed_replace_leaves_the_target_untouched_and_raises(tmp_path, monkeypatch):
    target = tmp_path / LUA_NAME
    target.write_bytes(OLD_LUA)
    os.chmod(target, 0o644)
    settings = make_settings(target)
    set_direct(settings, maxPlayers=24)

    def boom(src, dst, *args, **kwargs):
        raise OSError("injected replace failure")

    monkeypatch.setattr(os, "replace", boom)

    with pytest.raises(OSError, match="injected replace failure"):
        settings.write_file()

    assert target.read_bytes() == OLD_LUA, "the target is byte-identical after a failed swap"
    if os.name != "nt":          # Windows has no POSIX mode bits to preserve
        assert (os.stat(target).st_mode & 0o777) == 0o644
    assert leftover_temp_files(tmp_path) == []
    assert not (tmp_path / (LUA_NAME + ".bak")).exists()


def test_a_serializer_failure_leaves_the_target_untouched_and_raises(tmp_path, monkeypatch):
    target = tmp_path / LUA_NAME
    target.write_bytes(OLD_LUA)
    settings = make_settings(target)
    set_direct(settings, maxPlayers=24)

    def boom(*args, **kwargs):
        raise RuntimeError("injected serializer failure")

    monkeypatch.setattr(helper_module.luadata, "serialize", boom)

    with pytest.raises(RuntimeError, match="injected serializer failure"):
        settings.write_file()

    assert target.read_bytes() == OLD_LUA
    assert leftover_temp_files(tmp_path) == []
    assert not (tmp_path / (LUA_NAME + ".bak")).exists()


def test_empty_settings_still_refuses_to_write(tmp_path, caplog):
    target = tmp_path / LUA_NAME
    settings = make_settings(target)

    with caplog.at_level(logging.ERROR):
        settings.write_file()

    assert not target.exists()
    assert leftover_temp_files(tmp_path) == []
    assert "aborted due to empty set" in caplog.text


def test_yaml_mode_round_trips_and_keeps_a_bak(tmp_path):
    target = tmp_path / YAML_NAME
    settings = make_settings(target)
    set_direct(settings, maxPlayers=16, label="first")
    settings.write_file()
    first_bytes = target.read_bytes()
    assert not (tmp_path / (YAML_NAME + ".bak")).exists()

    set_direct(settings, maxPlayers=24)
    settings.write_file()

    assert (tmp_path / (YAML_NAME + ".bak")).read_bytes() == first_bytes
    reread = make_settings(target)
    assert dict(reread) == {"maxPlayers": 24, "label": "first"}
    assert leftover_temp_files(tmp_path) == []

    with target.open(encoding="utf-8") as handle:
        assert new_yaml().load(handle) == {"maxPlayers": 24, "label": "first"}
