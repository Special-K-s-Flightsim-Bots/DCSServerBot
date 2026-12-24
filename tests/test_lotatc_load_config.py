"""``LotAtc.load_config()`` before the mod is installed into the instance.

``Extension.__init__`` calls ``load_config()`` when the extension is enabled. On an instance whose
``Mods/Services/LotAtc`` directory does not exist yet (the mod was never installed there), the
config fixup must return the empty dict and leave the directory absent; the mod install populates
it and calls ``load_config()`` again. When the directory exists, the missing ``config.lua`` is
still copied from the node installation and parsed, and ``config.custom.lua`` is merged.
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from extensions.lotatc.extension import LotAtc

ORIGIN_LUA = 'lotatc_inst.options = { ["port"] = 10310, ["blue_password"] = "hunter2" }\n'
ORIGIN_PARSED = {"port": 10310, "blue_password": "hunter2"}


def _build(tmp_path, *, home_exists: bool):
    """A ``LotAtc`` built without its constructor, with a real node installation on disk."""
    node_inst = tmp_path / "lotatc_node"
    origin = node_inst / "server" / "2.9" / "Mods" / "services" / "LotAtc" / "config.lua"
    origin.parent.mkdir(parents=True)
    origin.write_text(ORIGIN_LUA, encoding="utf-8")

    instance_home = tmp_path / "instance"
    instance_home.mkdir()
    home = instance_home / "Mods" / "Services" / "LotAtc"

    ext = object.__new__(LotAtc)
    ext._name = "LotAtc"
    ext.config = {"installation": str(node_inst)}
    ext.server = SimpleNamespace(
        name="Test Server",
        instance=SimpleNamespace(name="Test", home=str(instance_home)),
    )
    ext.home = str(home)
    ext.log = logging.getLogger("tests.lotatc")
    if home_exists:
        home.mkdir(parents=True)
    return ext, home, origin


def test_missing_instance_home_returns_empty_without_creating_it(tmp_path):
    ext, home, origin = _build(tmp_path, home_exists=False)
    assert origin.exists()
    assert not home.exists()

    result = ext.load_config()

    assert result == {}
    assert not home.exists()


def test_existing_instance_home_copies_and_parses_the_origin(tmp_path):
    ext, home, origin = _build(tmp_path, home_exists=True)
    config_path = home / "config.lua"
    assert not config_path.exists()

    result = ext.load_config()

    assert result == ORIGIN_PARSED
    assert config_path.exists()
    assert config_path.read_text(encoding="utf-8") == ORIGIN_LUA


def test_existing_instance_home_merges_config_custom_lua(tmp_path):
    ext, home, _ = _build(tmp_path, home_exists=True)
    (home / "config.custom.lua").write_text(
        'lotatc_inst.options = { ["port"] = 10320, ["dedicated_mode"] = true }\n', encoding="utf-8"
    )

    result = ext.load_config()

    assert result == {"port": 10320, "blue_password": "hunter2", "dedicated_mode": True}
