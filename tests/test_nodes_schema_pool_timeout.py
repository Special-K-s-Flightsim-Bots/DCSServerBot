"""``pool_timeout``: declared at node level, typed, ranged, and equal to the code's constants.

``core/data/impl/nodeimpl.py`` reads the database pool's acquisition wait from the node's locals
(``pool_timeout(locals_)``, called from ``init_db``) and clamps it to ``POOL_TIMEOUT_MIN`` ..
``POOL_TIMEOUT_MAX``. The node schema is a CLOSED mapping, so an undeclared key is refused outright
by ``validation: strict`` and warned about on every boot by ``validation: lazy`` — while the value
is read from the YAML in both modes. The schema therefore has to declare the key, and the numbers it
declares have to be the numbers the code enforces: if they ever diverge, the schema is what is
wrong.

The pins below hold the declaration beside ``slow_system`` (node level, NOT inside ``database:``),
its type/range/default against the constants, the accepted and the refused values, the control (a
node without the key), the shipped sample, and the console's own field model — the admin node page
has to offer the control it validates.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from core.data.impl import nodeimpl

REPO_ROOT = Path(__file__).resolve().parent.parent
NODES_SCHEMA = REPO_ROOT / "schemas" / "nodes_schema.yaml"
NODES_SAMPLE = REPO_ROOT / "samples" / "nodes.yaml"

#: The schema files the bot's own loader hands pykwalify for ``nodes.yaml``: the node schema PLUS
#: every extension schema its ``include:`` resolves in (``core/data/impl/nodeimpl.py``,
#: ``configgen.schema_files_for``).
SCHEMA_FILES = ([str(NODES_SCHEMA)]
                + sorted(str(path) for path in (REPO_ROOT / "extensions").rglob("*_schema.yaml")))

#: A node block that satisfies everything the schema requires, so a case changes ONE thing.
HEAD = "Legion:\n  listen_address: 127.0.0.1\n  listen_port: 10042\n"


def _validate(text: str, tmp_path: Path) -> None:
    """Validate *text* as a ``nodes.yaml`` against the real schema.

    The ``func:`` helpers are stubbed: ``unique_port`` keeps a module-level port registry across
    calls, and ``dir_exists`` would look for the sample's Windows paths on this machine — neither is
    what these pins are about.
    """
    from pykwalify.core import Core

    extension = tmp_path / "ext.py"
    extension.write_text(
        "def unique_port(value, rule_obj, path):\n    return True\n"
        "def dir_exists(value, rule_obj, path):\n    return True\n"
        "def is_node(value, rule_obj, path):\n    return True\n"
        "def str_or_list(value, rule_obj, path):\n    return True\n"
        "def text_or_list(value, rule_obj, path):\n    return True\n",
        encoding="utf-8")
    source = tmp_path / "nodes.yaml"
    source.write_text(text, encoding="utf-8")
    Core(source_file=str(source), schema_files=SCHEMA_FILES,
         extensions=[str(extension)]).validate()


def _node_mapping() -> dict:
    """The node mapping of ``nodes_schema.yaml`` — the block every node's keys are declared in."""
    from ruamel.yaml import YAML

    document = YAML(typ="safe").load(NODES_SCHEMA.read_text(encoding="utf-8"))
    return document["mapping"]["regex;(.+)"]["mapping"]


def _console_field():
    """``pool_timeout`` as the admin node page's field model renders it."""
    from services.webservice import configgen

    tree = configgen.describe(configgen.load_schema(NODES_SCHEMA,
                                                    schema_files=SCHEMA_FILES))
    node = tree.children[0]                      # the regex;(.+) node entry
    for field in node.element.children:
        if field.key == "pool_timeout":
            return field
    raise AssertionError(f"no pool_timeout field on the node page: "
                         f"{[f.key for f in node.element.children]}")


# --------------------------------------------------- the declaration, beside slow_system

def test_the_schema_declares_pool_timeout_in_the_node_block():
    """The key is a node-level sibling of ``slow_system``, not a ``database:`` sub-key."""
    block = _node_mapping()
    assert "slow_system" in block, "the sibling this key is declared beside has moved"
    assert "pool_timeout" in block, "the closed node mapping does not declare pool_timeout"
    rule = block["pool_timeout"]
    assert rule["type"] == "float"
    assert rule["nullable"] is False
    assert rule["default"] == nodeimpl.POOL_TIMEOUT_DEFAULT
    assert rule["range"] == {"min": nodeimpl.POOL_TIMEOUT_MIN,
                             "max": nodeimpl.POOL_TIMEOUT_MAX}
    assert str(rule["desc"]).strip(), "the key carries no description"
    assert "connect_timeout" in rule["desc"] and "watchdog" in rule["desc"].lower(), \
        "the description has to say where the value sits on the ladder"
    assert float(rule["example"]) == nodeimpl.POOL_TIMEOUT_DEFAULT


def test_the_declared_range_holds_every_value_the_code_can_use():
    """``slow_system`` lifts the wait to 30 s, so 30 s has to be inside the declared range — and the
    ceiling stays under the 60 s ServiceBus watchdog that would otherwise report a pool stall as a
    hung listener."""
    assert (nodeimpl.POOL_TIMEOUT_MIN
            < nodeimpl.POOL_TIMEOUT_DEFAULT
            <= nodeimpl.POOL_TIMEOUT_SLOW
            <= nodeimpl.POOL_TIMEOUT_MAX)
    assert nodeimpl.POOL_TIMEOUT_MAX < 60.0


def test_the_key_is_not_a_database_sub_key():
    """It is read from the NODE's locals (``pool_timeout(self.locals)``), so declaring it under
    ``database:`` would document a key nothing reads."""
    assert "pool_timeout" not in _node_mapping()["database"]["mapping"]


# --------------------------------------------------------- the accepted and refused values

def test_a_node_carrying_pool_timeout_validates(tmp_path):
    """The whole point: ``validation: strict`` no longer refuses a node that sets the key."""
    _validate(HEAD + "  pool_timeout: 25\n", tmp_path)


@pytest.mark.parametrize("value", ["15.0", "20", "30.0", "45.0"])
def test_the_boundaries_and_a_whole_number_are_accepted(value, tmp_path):
    _validate(HEAD + f"  pool_timeout: {value}\n", tmp_path)


@pytest.mark.parametrize(("value", "why"), [
    ("60", "greater than max limit"),
    ("14.9", "less than min limit"),
    ("45.1", "greater than max limit"),
    ('"x"', "not of type 'float'"),
])
def test_the_schema_refuses_a_value_the_code_would_not_use(value, why, tmp_path):
    """The refusal names the RANGE (or the TYPE), not merely the key: a value the code would clamp
    away must not reach it at all."""
    from pykwalify.errors import SchemaError

    with pytest.raises(SchemaError) as raised:
        _validate(HEAD + f"  pool_timeout: {value}\n", tmp_path)
    assert "pool_timeout" in str(raised.value)
    assert why in str(raised.value), f"{value} was refused for another reason: {raised.value}"


def test_the_schema_refuses_the_key_inside_the_database_block(tmp_path):
    """Scope pin: the schema keeps the key where the code reads it."""
    from pykwalify.errors import SchemaError

    with pytest.raises(SchemaError) as raised:
        _validate(HEAD + "  database:\n    url: postgresql://dcssb:***@localhost:5432/dcssb\n"
                          "    pool_timeout: 25\n", tmp_path)
    assert "pool_timeout" in str(raised.value)
    assert "not defined" in str(raised.value)


def test_a_node_without_the_key_still_validates(tmp_path):
    """The control: every installation that never sets the key keeps working, and the code's default
    (20 s) applies."""
    _validate(HEAD, tmp_path)
    assert nodeimpl.pool_timeout({}) == nodeimpl.POOL_TIMEOUT_DEFAULT == 20.0
    assert nodeimpl.pool_timeout({"pool_timeout": 25}) == 25.0


# ------------------------------------------------------------------- the sample and the console

def test_the_shipped_sample_documents_the_key(tmp_path):
    """``samples/nodes.yaml`` explains the key beside ``slow_system``, and stays a valid config."""
    text = NODES_SAMPLE.read_text(encoding="utf-8")
    explained = [line for line in text.splitlines()
                 if line.lstrip().startswith("# pool_timeout:")]
    assert explained, "the sample no longer documents pool_timeout"
    assert any("slow_system" in line for line in explained), \
        "the sample does not say the value is lifted on slow_system"
    _validate(text, tmp_path)


def test_the_console_offers_the_control():
    """The admin node page builds its controls from this schema, so the key has to be a NUMBER field
    carrying the same default and bounds — otherwise the value is editable in Expert Mode only."""
    from services.webservice import configgen

    field = _console_field()
    assert field.kind == configgen.KIND_NUMBER
    assert field.default == nodeimpl.POOL_TIMEOUT_DEFAULT
    assert field.minimum == nodeimpl.POOL_TIMEOUT_MIN
    assert field.maximum == nodeimpl.POOL_TIMEOUT_MAX
    assert field.desc.strip(), "the control would render with no description"
