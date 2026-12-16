"""The four database-pool keys of the webservice config: declared, typed, and defaulted.

``services/webservice/db_pool.py`` reads ``db_pool_min``, ``db_pool_max``, ``db_pool_timeout`` and
``db_statement_timeout`` from the service config, and ``samples/services/webservice.yaml`` documents
them. The service schema is a closed mapping, so an undeclared key is refused at boot
(``ServiceInstallationError``) — the settings could not be written at all. These pins hold the
declaration: a config carrying all four validates and reads back as numbers, a wrong type is
refused, and a config carrying none of them still validates and resolves to the four defaults.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from services.webservice import db_pool

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "services" / "webservice" / "schemas" / "webservice_schema.yaml"
SAMPLE_PATH = REPO_ROOT / "samples" / "services" / "webservice.yaml"

#: The two keys every webservice config starts with; the pool keys are added beside them.
HEAD = "DEFAULT:\n  listen: 127.0.0.1\n  port: 9876\n"

#: The four keys with non-default values, written as a config body.
CONFIGURED = HEAD + (
    "  db_pool_min: 3\n"
    "  db_pool_max: 6\n"
    "  db_pool_timeout: 5.5\n"
    "  db_statement_timeout: 8000\n"
)


def _validate(text: str, tmp_path: Path) -> None:
    """Validate *text* against the service schema with a stand-in for the one port rule."""
    from pykwalify.core import Core
    extension = tmp_path / "ext.py"
    extension.write_text("def unique_port(value, rule_obj, path):\n    return True\n",
                         encoding="utf-8")
    source = tmp_path / "webservice.yaml"
    source.write_text(text, encoding="utf-8")
    Core(source_file=str(source), schema_files=[str(SCHEMA_PATH)],
         extensions=[str(extension)]).validate()


# ------------------------------------------------------------------ the four keys are writable

def test_a_config_with_all_four_keys_validates(tmp_path):
    _validate(CONFIGURED, tmp_path)


def test_a_config_with_all_four_keys_resolves_to_the_numbers_given():
    """Each key is read back as the number written — never as a string."""
    settings = db_pool.resolved({"db_pool_min": 3, "db_pool_max": 6,
                                 "db_pool_timeout": 5.5, "db_statement_timeout": 8000})
    assert settings == {"min_size": 3, "max_size": 6, "timeout": 5.5, "statement_timeout": 8000}
    assert isinstance(settings["min_size"], int)
    assert isinstance(settings["max_size"], int)
    assert isinstance(settings["timeout"], float)
    assert isinstance(settings["statement_timeout"], int)


def test_the_schema_declares_each_key_with_its_default(tmp_path):
    """The four rules carry the numbers the code defaults to, so the schema never promises
    something ``db_pool.resolved`` would not do with an absent key."""
    from ruamel.yaml import YAML
    document = YAML(typ="safe").load(SCHEMA_PATH.read_text(encoding="utf-8"))
    block = document["mapping"]["DEFAULT"]["mapping"]
    defaults = {key: block[key]["default"] for key in
                ("db_pool_min", "db_pool_max", "db_pool_timeout", "db_statement_timeout")}
    assert defaults == {"db_pool_min": db_pool.DEFAULT_MIN,
                        "db_pool_max": db_pool.DEFAULT_MAX,
                        "db_pool_timeout": db_pool.DEFAULT_TIMEOUT,
                        "db_statement_timeout": db_pool.DEFAULT_STATEMENT_TIMEOUT}
    assert block["db_pool_timeout"]["type"] == "float"
    for key in ("db_pool_min", "db_pool_max", "db_statement_timeout"):
        assert block[key]["type"] == "int", f"{key} must be an int rule"
        assert block[key]["nullable"] is False, f"{key} must not be nullable"


# ---------------------------------------------------------------- a wrong type is refused

@pytest.mark.parametrize(("key", "value"), [
    ("db_pool_max", '"eight"'),
    ("db_pool_min", "3.5"),
    ("db_pool_min", '"2"'),
    ("db_statement_timeout", "soon"),
    ("db_pool_timeout", "[10]"),
])
def test_the_schema_refuses_a_wrong_type(key, value, tmp_path):
    from pykwalify.errors import SchemaError
    with pytest.raises(SchemaError):
        _validate(f"{HEAD}  {key}: {value}\n", tmp_path)


# ---------------------------------------------------------------- the control: nothing written

def test_a_config_with_no_pool_keys_validates_and_keeps_the_defaults(tmp_path):
    """Every existing installation has this shape: no key at all, the code's defaults."""
    _validate(HEAD, tmp_path)
    assert db_pool.resolved({}) == {"min_size": db_pool.DEFAULT_MIN,
                                    "max_size": db_pool.DEFAULT_MAX,
                                    "timeout": db_pool.DEFAULT_TIMEOUT,
                                    "statement_timeout": db_pool.DEFAULT_STATEMENT_TIMEOUT}
    assert db_pool.resolved({}) == {"min_size": 2, "max_size": 8,
                                    "timeout": 10.0, "statement_timeout": 15000}


def test_the_shipped_sample_validates(tmp_path):
    """The sample documents the four keys in comments, so it is still a valid config."""
    text = SAMPLE_PATH.read_text(encoding="utf-8")
    for key in ("db_pool_min", "db_pool_max", "db_pool_timeout", "db_statement_timeout"):
        assert key in text, f"the sample no longer documents {key}"
    _validate(text, tmp_path)


# ---------------------------------------------------------------- the boot path: no refusal

def test_the_service_starts_from_a_config_carrying_the_four_keys(monkeypatch, tmp_path):
    """``validation: strict`` runs inside the real ``__init__``: reaching an app means the four
    keys no longer raise ``ServiceInstallationError``."""
    import types
    import core.commandline as commandline
    monkeypatch.setattr(commandline, "COMMAND_LINE_ARGS",
                        types.SimpleNamespace(node="master", config="config"))
    directory = tmp_path / "services"
    directory.mkdir(parents=True)
    (directory / "webservice.yaml").write_text(CONFIGURED, encoding="utf-8")
    node = types.SimpleNamespace(config_dir=str(tmp_path), pool=None, apool=None,
                                 config={"validation": "strict"}, name="master")

    from services.webservice.service import WebService
    service = WebService(node)
    assert service.app is not None
    assert service.server.config.host == "127.0.0.1"
    assert service.server.config.port == 9876
    config = service.get_config()
    assert config["db_pool_min"] == 3
    assert config["db_pool_max"] == 6
    assert config["db_pool_timeout"] == 5.5
    assert config["db_statement_timeout"] == 8000
    assert db_pool.resolved(config) == {"min_size": 3, "max_size": 6,
                                        "timeout": 5.5, "statement_timeout": 8000}

