from __future__ import annotations

import inspect
import logging
import os

from abc import ABC
from core import utils, Port
from enum import Enum
from functools import wraps
from pathlib import Path
from typing import Callable, Any, TYPE_CHECKING

from core.const import DEFAULT_TAG
from core.data.dataobject import DataObject

if TYPE_CHECKING:
    from core import Server, NodeImpl
    from .registry import ServiceRegistry

from core.utils.yaml_helper import new_yaml
from pykwalify.errors import PyKwalifyException
from ruamel.yaml.error import MarkedYAMLError

__all__ = [
    "proxy",
    "Service",
    "ServiceProxy",
    "ServiceInstallationError"
]

logger = logging.getLogger(__name__)


def serialize_params(params: dict[str, Any]) -> dict[str, Any]:
    """The wire form of an RPC's *params*: references become their names, enums their values.

    A reference object is not JSON-serialisable, and the message is stored in a JSONB column, so
    every one of them travels as its name and the answering process resolves the name back into an
    object (``ServiceBus.rpc``). ``Server`` and ``Instance`` are ``DataObject``s; ``Node`` is not —
    it is a plain ABC — and that difference is why a ``node:`` parameter used to reach the store as
    a live object. Containers are walked, so a reference nested in a list or a dict is dereferenced
    too.
    """
    from core import Node

    def serialize(value: Any) -> Any:
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, (DataObject, Node)):
            return value.name
        if isinstance(value, dict):
            return {key: serialize(val) for key, val in value.items()}
        if isinstance(value, list):
            return [serialize(item) for item in value]
        if isinstance(value, tuple):
            return [serialize(item) for item in value]
        return value

    return {key: serialize(value) for key, value in params.items()}


def proxy(_func: Callable[..., Any] | None = None, *, timeout: float = 60):
    """
    Can be used as a decorator to any service method, that should act as a remote call, if the server provided
    is not on the same node.

    @proxy
    async def my_fancy_method(self, server: Server, *args, **kwargs) -> Any:
        ...

    This will call my_fancy_method on the remote node if the server is remote, and on the local node, if it is not.
    """
    def decorator(original_function: Callable[..., Any]):
        @wraps(original_function)
        async def wrapper(self, *args, **kwargs):
            signature = inspect.signature(original_function)
            bound_args = signature.bind(self, *args, **kwargs)
            bound_args.apply_defaults()
            arg_dict = {k: v for k, v in bound_args.arguments.items() if k != "self"}

            # Dereference reference objects and Enum values in parameters
            params = serialize_params({
                k: v
                for k, v in arg_dict.items()
                if v is not None  # Ignore None values
            })

            call = {
                "command": "rpc",
                "service": self.__class__.__name__,
                "method": original_function.__name__,
                "params": params
            }

            # Try to pick the node from the functions arguments
            node = None
            if arg_dict.get("server"):
                node = arg_dict["server"].node
            elif arg_dict.get("instance"):
                node = arg_dict["instance"].node
            elif arg_dict.get("node"):
                node = arg_dict["node"]

            # Log an error if no valid object is found
            if node is None:
                raise ValueError(
                    f"Cannot proxy function {original_function.__name__}: no valid reference object found in arguments. "
                    f"Expected 'server', 'instance', or 'node' parameter with valid node reference.")

            # If the node is remote, send the call synchronously
            if node.is_remote:
                data = await self.bus.send_to_node_sync(call, node=node.name, timeout=timeout)
                return data

            # Otherwise, call the original function directly
            return await original_function(self, *args, **kwargs)
        return wrapper

    # If used as @proxy(timeout=nn)
    if _func is None:
        return decorator

    # If used as @proxy without parentheses
    return decorator(_func)


class Service(ABC):

    def __init__(self, node: NodeImpl, name: str | None = None):
        self.name = name or self.__class__.__name__
        self.running: bool = False
        self.node = node
        self.log = logging.getLogger(f"{self.__class__.__module__}.{self.__class__.__name__}")
        self.pool = node.pool
        self.apool = node.apool
        self.config = node.config
        self.locals = self.read_locals()
        self._config = dict[str, dict]()

    async def start(self, *args, **kwargs):
        """Start this service. If called from a cascade, we only start
        ourselves; otherwise we first ask the registry to start all
        dependencies, then start ourselves."""

        from .registry import ServiceRegistry

        # Registry-driven call – we are already inside a cascade
        if getattr(self, "_in_registry_cascade", False):
            self.log.info(f'  => Starting Service {self.name} ...')
            self.running = True
            return

        # Direct start – trigger dependency startup first
        self._in_registry_cascade = True
        try:
            await ServiceRegistry.start_service(self.__class__)
        finally:
            self.log.info(f'  => Service {self.name} started.')
            self._in_registry_cascade = False

        # After dependencies are up, start ourselves
        # (but only if we haven’t already been started by the cascade)
        if not self.running:
            self.log.info(f'  => Starting Service {self.name} ...')
            self.running = True

    async def stop(self, *args, **kwargs):
        """Stop this service.  If called from a cascade, we only stop
        ourselves; otherwise we first ask the registry to kill all
        dependents, then stop ourselves."""

        from .registry import ServiceRegistry

        # Registry‑driven call – we are already inside a cascade
        if getattr(self, "_in_registry_cascade", False):
            self.running = False
            self.log.info(f'  => Service {self.name} stopped.')
            return

        # Direct stop – trigger the cascade first
        self._in_registry_cascade = True
        try:
            await ServiceRegistry.stop_service(self.__class__)
        finally:
            self._in_registry_cascade = False

        # After dependents are gone, stop ourselves
        # (but only if we haven’t already been stopped by the cascade)
        if self.running:
            self.running = False
            self.log.info(f'  => Service {self.name} stopped.')

    async def switch(self, master: bool):
        ...

    def is_running(self) -> bool:
        return self.running

    async def plugin_ready(self, name: str | None = None) -> bool:
        """Whether the plugin this service reads from has finished its migration.

        ``name`` defaults to the plugin this service class is registered against. A service with no
        plugin bound has nothing to wait for. The plugin's ``version.py`` is what it DECLARES and its
        ``plugins`` row is what it has migrated TO; ``Plugin._init_db`` writes that row last, after
        the whole update file, so an equal row means a complete schema. A missing row or any other
        version answers "not yet".

        The row is read on every call and never cached: a migration can commit between two ticks.
        """
        from .registry import ServiceRegistry
        from core.plugin import declared_version

        plugin = name or ServiceRegistry._plugins.get(self.__class__)
        if not plugin:
            return True
        async with self.apool.connection() as conn:
            cursor = await conn.execute('SELECT version FROM plugins WHERE plugin = %s', (plugin,))
            row = await cursor.fetchone()
        return bool(row) and row[0] == declared_version(plugin)

    def read_locals(self) -> dict:
        filename = os.path.join(self.node.config_dir, 'services', f'{self.name.lower()}.yaml')
        if not os.path.exists(filename):
            return {}
        self.log.debug(f'  - Reading service configuration from {filename} ...')
        try:
            #: The schemas live in the PACKAGE tree, not under the working directory: a relative join
            #: here silently skipped validation whenever the bot was started from anywhere but the
            #: repository root, so a strict install could accept a document it should refuse.
            path = Path(__file__).resolve().parents[2] / 'services' / self.name.lower() / 'schemas'
            validation = self.node.config.get('validation', 'lazy')
            if os.path.exists(path) and validation in ['strict', 'lazy']:
                schema_files = [str(x) for x in Path(path).glob('*.yaml')]
                if schema_files:
                    utils.validate(filename, schema_files, raise_exception=(validation == 'strict'))
                else:
                    self.log.warning(f'No schema file for service "{self.name}" found.')

            return new_yaml().load(Path(filename).read_text(encoding='utf-8'))
        except (MarkedYAMLError, PyKwalifyException) as ex:
            raise ServiceInstallationError(self.name, ex.__str__())

    def save_config(self):
        with open(os.path.join(self.node.config_dir, 'services', f'{self.name.lower()}.yaml'),
                  mode='w', encoding='utf-8') as outfile:
            new_yaml().dump(self.locals, outfile)

    def get_config(self, server: Server | None = None, **kwargs) -> dict:
        if not server:
            return self.locals.get(DEFAULT_TAG, {})
        if server.node.name not in self._config:
            self._config[server.node.name] = {}
        if server.instance.name not in self._config[server.node.name]:
            self._config[server.node.name][server.instance.name] = utils.deep_merge(
                    self.locals.get(DEFAULT_TAG, {}),
                    self.locals.get(server.node.name, self.locals).get(server.instance.name, {})
            )
        return self._config.get(server.node.name, {}).get(server.instance.name, {})

    def reload(self):
        self.locals = self.read_locals()

    def get_ports(self) -> dict[str, Port]:
        return {}


class ServiceInstallationError(Exception):
    def __init__(self, service: str, reason: str):
        super().__init__(f'Service "{service.title()}" could not be installed: {reason}')


class ServiceProxy:
    def __init__(self, service_type: type, *, timeout: int | float | None = 30.0):
        self._service_type = service_type
        self._service_name = service_type.__name__
        self._timeout = timeout

    @property
    def name(self) -> str:
        return self._service_name

    @property
    def running(self) -> bool:
        return True

    def is_running(self) -> bool:
        return True

    def get_ports(self) -> dict:
        return {}

    async def start(self, *args, **kwargs):
        return None

    async def stop(self, *args, **kwargs):
        return None

    async def switch(self, master: bool):
        return None

    def __repr__(self) -> str:
        return f"<ServiceProxy service={self._service_name}>"

    def __getattr__(self, method_name: str) -> Callable[..., Any]:
        if method_name.startswith("_"):
            raise AttributeError(method_name)

        method = getattr(self._service_type, method_name, None)
        if method is None or not callable(method):
            raise AttributeError(
                f"{self._service_name!s} proxy only supports method calls. "
                f"Attribute {method_name!r} is not a callable service method."
            )

        async def rpc_method(*args, **kwargs):
            from .registry import ServiceRegistry
            from services.servicebus import ServiceBus

            bus = ServiceRegistry.get(ServiceBus)
            if not bus:
                raise RuntimeError("ServiceBus is not available; cannot perform RPC call.")

            params = self._build_params(method_name, args, kwargs)

            return await bus.send_to_node_sync({
                "command": "rpc",
                "service": self._service_name,
                "method": method_name,
                "params": params
            }, timeout=self._timeout)

        return rpc_method

    def _build_params(self, method_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        params = dict(kwargs)

        method: Callable | None = getattr(self._service_type, method_name, None)
        if method:
            signature = inspect.signature(method)
            parameter_names = [
                name for name, parameter in signature.parameters.items()
                if name != "self"
                and parameter.kind in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD
                )
            ]

            if len(args) > len(parameter_names):
                raise TypeError(
                    f"{self._service_name}.{method_name}() takes {len(parameter_names)} positional arguments "
                    f"but {len(args)} were given"
                )

            for name, value in zip(parameter_names, args):
                if name in params:
                    raise TypeError(f"{self._service_name}.{method_name}() got multiple values for argument '{name}'")
                params[name] = value

        elif args:
            raise TypeError(
                f"Can not call {self._service_name}.{method_name}() with positional arguments because "
                f"the method does not exist on the service type."
            )

        return self._serialize_params(params)

    def _serialize_params(self, params: dict[str, Any]) -> dict[str, Any]:
        return serialize_params(params)
