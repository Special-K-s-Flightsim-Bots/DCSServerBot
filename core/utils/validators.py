from __future__ import annotations

import datetime
import importlib.util
import logging
import os
import re
import sys
import threading
from collections.abc import Mapping

from core.const import DEFAULT_TAG
from core.commandline import COMMAND_LINE_ARGS
from pathlib import Path
from pykwalify import partial_schemas
from pykwalify.core import Core
from pykwalify.errors import SchemaError, CoreError, PyKwalifyException, UnknownError
from pykwalify.rule import Rule
from typing import Any, Type, ClassVar, cast

logger = logging.getLogger(__name__)

# Lock to avoid race conditions while parsing
_pykwalify_lock = threading.RLock()

#: The ``func:`` helpers pykwalify loads are defined in THIS file, and pykwalify resolves a relative
#: extension path against the process working directory. Stated absolutely, beside the module, the
#: extension is found whatever directory the bot (or a test run) is started from.
EXTENSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'validators.py')

Text = int | str

_types: dict[Any, str] = {
    str: "str",
    int: "int",
    float: "float",
    bool: "bool",
    datetime.datetime: "timestamp",
    datetime.date: "date",
    Text: "text"
}

__all__ = [
    "file_exists",
    "dir_exists",
    "obsolete",
    "unique_port",
    "any_of",
    "seq_or_map",
    "bool_or_map",
    "str_or_map",
    "int_or_map",
    "bool_or_list",
    "str_or_list",
    "int_or_list",
    "text_or_list",
    "int_csv_or_list",
    "str_csv_or_list",
    "check_main_structure",
    "is_node",
    "is_server",
    "is_element",
    "validate"
]

# ruamel YAML support
from ruamel.yaml import YAML
yaml = YAML()

# Global ports that survive multiple loads
if 'ports' not in vars(sys):
    ports: dict[str, dict[int, str]] = {}
    setattr(sys, 'ports', ports)
else:
    ports = getattr(sys, 'ports')


def _dcs_blocks(data) -> dict[str, dict]:
    """``{node: DCS block}`` for every node of *data* that DECLARES a DCS installation.

    READ ONCE with the rest of ``nodes.yaml``; a node with no ``DCS:`` key is simply absent from the
    result, which is the truthful "this node runs no DCS". The block is COPIED, so a caller may read
    ``installation`` / ``autoupdate`` without holding the parsed document.

    Never raises: a node whose own value is not a mapping (a bare ``node:``) and a ``DCS:`` value that
    is not a mapping are both handled without an exception. A ``DCS:`` KEY that is present counts as
    declared, even when its value is unusable — only an absent key means "no installation", and the
    direction of that error is deliberate (a caller then polls the node, whose own answer settles it).
    """
    blocks: dict[str, dict] = {}
    for node, node_config in (data or {}).items():
        try:
            if not isinstance(node_config, Mapping) or "DCS" not in node_config:
                continue
            block = node_config.get("DCS")
            blocks[str(node)] = dict(block) if isinstance(block, Mapping) else {}
        except Exception:  # noqa: BLE001 - a config oddity must not break the reader
            continue
    return blocks


class NodeData:
    """The parsed node configuration: node names, their instances, servers and DCS blocks.

    PARSED ONCE PER PROCESS (a singleton, built on first use), so an edit of ``nodes.yaml`` while
    the bot runs is seen on the next bot restart, never on the next read.
    """
    _instance: ClassVar[NodeData | None] = None
    _lock = threading.Lock()  # make it thread-safe

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:  # Double-checked locking pattern
                if not cls._instance:
                    cls._instance = super(NodeData, cls).__new__(cls)
                    if not cls._instance:
                        return None
                    cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        # Only initialize the attributes once
        try:
            config_path = Path(os.path.join(COMMAND_LINE_ARGS.config, 'nodes.yaml'))
            data = yaml.load(config_path.read_text(encoding='utf-8'))
            self._nodes: list[str] = list(data.keys())
            self._instances: dict[str, list[str]] = {
                node: list(data[node]['instances'].keys())
                for node in self._nodes
                if data[node] and data[node].get('instances')
            }
            self._all_instances: dict[str, int] = {}
            for node, instances in self._instances.items():
                for instance in instances:
                    self._all_instances[instance] = self._all_instances.get(instance, 0) + 1
            self._dcs: dict[str, dict] = _dcs_blocks(data)
        except Exception as ex:
            raise UnknownError(error_key=ex, path='nodes.yaml')

        try:
            config_path = Path(os.path.join(COMMAND_LINE_ARGS.config, 'servers.yaml'))
            data = yaml.load(config_path.read_text(encoding='utf-8'))
            self._servers = list(data.keys())
        except Exception as ex:
            raise UnknownError(error_key=ex, path='servers.yaml')

    @property
    def nodes(self):
        return self._nodes

    @property
    def instances(self):
        return self._instances

    @property
    def servers(self):
        return self._servers

    @property
    def all_instances(self):
        return self._all_instances

    @property
    def dcs(self) -> dict[str, dict]:
        """``{node: DCS block}`` for every node that declares a DCS installation (a node without one
        is ABSENT, not empty). Read once with the rest of ``nodes.yaml`` — see :class:`NodeData`."""
        return self._dcs


def get_node_data() -> NodeData:
    return cast(NodeData, NodeData())


def _is_valid(path: str) -> bool:
    if path and path.split("/")[1] in [DEFAULT_TAG, COMMAND_LINE_ARGS.node, 'backups', 'commands']:
        return True
    return False


def file_exists(value, _, path) -> bool | str:
    if _is_valid(path):
        filename = os.path.expandvars(value)
        # do not check files with replacements
        if '{' in filename:
            return True
        if not os.path.exists(filename) or not os.path.isfile(filename):
            return f'File "{value}" does not exist or is no file'
    return True


def dir_exists(value, _, path) -> str | bool:
    if _is_valid(path):
        filename = os.path.expandvars(value)
        # do not check dirs with replacements
        if '{' in filename:
            return True
        if not os.path.exists(filename) or not os.path.isdir(filename):
            return f'Directory "{value}" does not exist or is no directory'
    return True


def deprecated(_value, rule_obj, path) -> str | bool:
    message = f'Parameter "{os.path.basename(path)}" is deprecated.'
    enum = rule_obj.schema_str.get('enum', [])
    if enum:
        message += ' ' + ' '.join(enum)
    message += f' Path "{path}"'
    logger.warning(message)
    rule_obj.enum = None
    return True


def obsolete(_value, _rule_obj, path) -> str | bool:
    if _is_valid(path):
        logger.warning(f'"{os.path.basename(path)}" is obsolete and will be set by the bot: Path "{path}"')
    return True


def unique_port(value, _, path) -> str | bool:
    if _is_valid(path):
        try:
            value = int(value)
            if value < 1024 or value > 65535:
                raise ValueError
        except ValueError:
            return f"{value} is not a valid port"
        node = path.split("/")[1]
        if node not in ports:
            ports[node] = {}
        if value in ports[node] and ports[node][value] != path:
            return f"Port {value} is already in use in {ports[node][value]}"
        ports[node][value] = path
    return True


def _load_schema(include_name: str, _path: str) -> str:
    partial_schema_rule = partial_schemas.get(include_name)
    if not partial_schema_rule:
        existing_schemas = ", ".join(sorted(partial_schemas.keys()))
        raise ValueError(f"Cannot find partial schema with name '{include_name}'. "
                         f"Existing partial schemas: '{existing_schemas}'")
    return partial_schema_rule.schema


def _core(**kwargs) -> Core:
    """Build a Core whose ``func:`` helpers are read from this file.

    pykwalify loads extension files through ``SourceFileLoader.load_module()``, which Python 3.15
    removed; :func:`_load_extension` performs the same load with ``exec_module()``.
    """
    c = Core(extensions=[], **kwargs)
    c.loaded_extensions = [_load_extension()]
    return c


def _load_extension():
    """Execute this file into a NEW module object — the state pykwalify's own loader produced.

    Each Core gets its own module, so ``COMMAND_LINE_ARGS`` and the ``NodeData`` singleton are
    re-read for every validation instead of being frozen at the first import.
    """
    spec = importlib.util.spec_from_file_location(f'{__name__}._extension', EXTENSION_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _validate_schema(schema, value, path):
    with _pykwalify_lock:
        c = _core(source_data=value, schema_data=schema)
        try:
            c.validate()
        except SchemaError as ex:
            raise SchemaError(msg=ex.msg, path=path + '/' + ex.path.lstrip('/'))


def any_of(value, rule_obj, path):
    errors = []
    for include_name in rule_obj.schema_str.get('enum', []):
        try:
            _validate_schema(_load_schema(include_name, path), value, path)
            # only one schema fits, so break after we found it
            break
        except ValueError as ex:
            # schema could not be found - return with error
            return str(ex)
        except (SchemaError, CoreError) as ex:
            # store potential errors so that we can print them if no schema matches
            errors.append(ex)
    else:
        msg = []
        new_path = set()
        for error in errors:
            path_part = re.findall(r"Path: '([^']*)'\.", error.msg)
            if path_part and path_part[0]:
                new_path.add(error.path + path_part[0].lstrip('/'))
            else:
                new_path.add(error.path)
            msg.append(re.sub(r"Path: '[^']*'\.", "", error.msg).strip())
        raise SchemaError(msg='\n'.join(msg), path='\n'.join(new_path))
    rule_obj.enum = None
    return True


def one_of(_value, _rule_obj, _path) -> bool:
    """A fixed-alternative ``regex;(a|b)`` container whose names are SPELLINGS of ONE section.

    A MARKER, read by the configuration console (``services/webservice/configgen.py:ONE_OF_FUNC``):
    once a file carries one spelling, the console offers no other, so the same block can never be
    written twice under two names. Validation itself is unaffected — the pattern already allows any of
    the names, and this returns True.
    """
    return True


def seq_or_map(value, rule_obj, path) -> str | bool:
    if isinstance(value, list):
        include_name = rule_obj.schema_str.get('enum')[0]
    elif isinstance(value, dict):
        include_name = rule_obj.schema_str.get('enum')[1]
    else:
        return f"Value {value} is not list or dict."
    try:
        schema = _load_schema(include_name, path)
    except ValueError as ex:
        return str(ex)
    _validate_schema(schema, value, path)
    rule_obj.enum = None
    return True


def _scalar_or_map(t: Type, value: Any, rule_obj: Rule, path: str) -> str | bool:
    if isinstance(value, dict):
        try:
            schema = _load_schema(rule_obj.schema_str.get('enum')[0], path)
        except ValueError as ex:
            return str(ex)
        _validate_schema(schema, value, path)
    elif not isinstance(value, t):
        return f"Value {value} is not {t.__name__} or dict."
    rule_obj.enum = None
    return True


def bool_or_map(value, rule_obj, path):
    return _scalar_or_map(bool, value, rule_obj, path)


def str_or_map(value, rule_obj, path):
    return _scalar_or_map(str, value, rule_obj, path)


def int_or_map(value, rule_obj, path):
    return _scalar_or_map(int, value, rule_obj, path)


def _scalar_or_list(t: Type, value: Any, rule_obj: Rule, path: str):
    if isinstance(value, list):
        if rule_obj.enum:
            try:
                schema = _load_schema(rule_obj.enum[0], path)
            except ValueError as ex:
                return str(ex)
        else:
            _type = {
                'type': _types[t],
            }
            if rule_obj.nullable is not None:
                _type['nullable'] = rule_obj.nullable
            if rule_obj.pattern is not None:
                _type['pattern'] = rule_obj.pattern
            schema = {
                'type': 'seq',
                'nullable': False,
                'sequence': [
                    _type
                ]
            }
        _validate_schema(schema, value, path)
        rule_obj.pattern = None
        rule_obj.patten_regexp = None
    elif not isinstance(value, t):
        return f"Value {value} is not {t.__name__} or list."
    rule_obj.enum = None
    return True


def bool_or_list(value, rule_obj, path):
    return _scalar_or_list(bool, value, rule_obj, path)


def str_or_list(value, rule_obj, path):
    return _scalar_or_list(str, value, rule_obj, path)


def int_or_list(value, rule_obj, path):
    return _scalar_or_list(int, value, rule_obj, path)


def text_or_list(value, rule_obj, path):
    return _scalar_or_list(Text, value, rule_obj, path)


def _csv_or_list(t, value, rule_obj, path) -> str | bool:
    if isinstance(value, list):
        if rule_obj.enum:
            try:
                schema = _load_schema(rule_obj.enum[0], path)
            except ValueError as ex:
                return str(ex)
        else:
            _type = {
                'type': _types[t],
            }
            if rule_obj.nullable is not None:
                _type['nullable'] = rule_obj.nullable
            if rule_obj.pattern is not None:
                _type['pattern'] = rule_obj.pattern
            schema = {
                'type': 'seq',
                'nullable': False,
                'sequence': [
                    _type
                ]
            }
        _validate_schema(schema, value, path)
        rule_obj.pattern = None
        rule_obj.patten_regexp = None
    elif not isinstance(value, str):
        return f"Value {value} is not string or list."
    rule_obj.enum = None
    return True


def int_csv_or_list(value, rule_obj, path):
    rule_obj.pattern = "^(\\d+)(,\\d+)*$"
    return _csv_or_list(int, value, rule_obj, path)


def str_csv_or_list(value, rule_obj, path):
    rule_obj.pattern = r"^\[?[a-zA-Z0-9]+(,[a-zA-Z0-9]+)*\]?$"
    return _csv_or_list(str, value, rule_obj, path)


def is_node(value, _rule_obj, _path) -> bool:
    node_data = get_node_data()
    for instance in value.keys():
        if instance not in node_data.all_instances:
            return False
    return True


def is_server(value, rule_obj, path) -> str | bool:
    if isinstance(value, list):
        for server in value:
            if not is_server(server, rule_obj, path):
                return f'No server with name/pattern "{server}" found.'
        return True

    node_data = get_node_data()
    try:
        for server in node_data.servers:
            if re.match(value, server):
                return True
        return False
    except re.error as ex:
        return f'Invalid regular expression: "{ex.pattern}"'


def is_element(value, _rule_obj, path) -> bool:
    if path == '/DEFAULT':
        return True
    node_data = get_node_data()
    for instance in value.keys():
        if instance in node_data.all_instances:
            return False
    return True


def check_main_structure(value, _rule_obj, path) -> str | bool:
    node_data = get_node_data()
    for element in value.keys():
        if element == 'DEFAULT':
            if any(item in value[element].keys() for item in node_data.instances):
                raise SchemaError(msg="Schema validation failed:\n- The DEFAULT tag must not have any instances!",
                                  path=path)
        elif element in node_data.nodes:
            if value[element] is None:
                raise SchemaError(msg=f"Schema validation failed:\n- Node {element} must not be empty!", path=path)
            for instance in value[element].keys():
                if instance not in node_data.instances.get(element, {}):
                    raise SchemaError(
                        msg=f"Schema validation failed:\n- {instance} is not an instance name of node {element}!",
                        path=path + '/' + element
                    )
        elif element in node_data.all_instances:
            if node_data.all_instances[element] > 1:
                raise SchemaError(
                    msg=f"Schema validation failed:\n- Instance name {element} is ambiguous. "
                        f"You must add a node name to your yaml structure!",
                    path=path
                )
        elif element in ['commands', 'chat_commands']:
            continue
        else:
            raise SchemaError(msg=f"Schema validation failed:\n- {element} is neither a node nor an instance name!",
                              path=path)
    return True


def validate(source_file: str, schema_files: list[str], *, raise_exception: bool = False):
    with _pykwalify_lock:
        c = _core(source_file=source_file, schema_files=schema_files, file_encoding='utf-8')
        try:
            c.validate(raise_exception=True)
        except PyKwalifyException as ex:
            if ex.error_key:
                source_file = ex.error_key
            if raise_exception:
                raise
            if isinstance(ex, SchemaError):
                logger.warning(f"{source_file}: {ex.msg}")
            elif isinstance(ex, UnknownError):
                logger.error(f'Error while parsing {ex.path}:\n{ex.error_key}')
            else:
                logger.error(f'Error while parsing {source_file}:\n{ex}', exc_info=ex)
