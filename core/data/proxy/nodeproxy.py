from __future__ import annotations

import json
import os

import psycopg

from core.data.node import Node, UploadStatus, SortOrder
from core.data.proxy.instanceproxy import InstanceProxy
from core.services.registry import ServiceRegistry
from core.utils import async_cache, cache_with_expiration
from pathlib import Path
from psycopg import sql
from typing import TYPE_CHECKING, Mapping, cast
from typing_extensions import override

from core.utils.yaml_helper import new_yaml

if TYPE_CHECKING:
    from core import Instance, Server
    from core import NodeImpl

__all__ = ["NodeProxy"]


class NodeProxy(Node):
    def __init__(self, local_node: NodeImpl, name: str, public_ip: str, dcs_version: str):
        from services.servicebus import ServiceBus

        super().__init__(name, local_node.config_dir)
        self.local_node = local_node
        self.pool = self.local_node.pool
        self.apool = self.local_node.apool
        self.cpool = self.local_node.cpool
        self.log = self.local_node.log
        self._public_ip = public_ip
        self.locals = self.read_locals()
        self.bus = cast(ServiceBus, ServiceRegistry.get(ServiceBus))
        self.slow_system = self.locals.get('slow_system', False)
        self.dcs_version = dcs_version
        self.is_remote = True

    @override
    @property
    def master(self) -> bool:
        return False

    @override
    @master.setter
    def master(self, value: bool):
        raise NotImplementedError()

    @override
    @property
    def claimed_master(self) -> bool:
        return self.master

    @override
    @property
    def public_ip(self) -> str:
        return self._public_ip

    @public_ip.setter
    def public_ip(self, public_ip: str):
        self._public_ip = public_ip

    @override
    @property
    def installation(self) -> str | None:
        raise NotImplementedError()

    @override
    def read_locals(self) -> dict:
        _locals = dict()
        config_file = os.path.join(self.config_dir, 'nodes.yaml')
        if os.path.exists(config_file):
            node: dict = new_yaml().load(Path(config_file).read_text(encoding='utf-8')).get(self.name)
            if not node:
                return {}
            for name, element in node.items():
                if name == 'instances':
                    for _name, _element in element.items():
                        self.instances[_name] = InstanceProxy(name=_name, node=self, locals=_element)
                else:
                    _locals[name] = element
        return _locals

    @override
    async def shutdown(self, rc: int = -2):
        await self.bus.send_to_node({
            "command": "rpc",
            "object": "Node",
            "method": "shutdown",
            "params": {
                "rc": rc
            }
        }, node=self.name)

    @override
    async def restart(self):
        await self.bus.send_to_node({
            "command": "rpc",
            "object": "Node",
            "method": "restart"
        }, node=self.name)

    @override
    async def upgrade_pending(self) -> bool:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "upgrade_pending"
        }, node=self.name, timeout=timeout)

    @override
    async def upgrade_is_major(self) -> bool:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "upgrade_is_major"
        }, node=self.name, timeout=timeout)

    @override
    async def upgrade(self):
        await self.bus.send_to_node({
            "command": "rpc",
            "object": "Node",
            "method": "upgrade"
        }, node=self.name)

    @override
    async def dcs_update(self, branch: str | None = None, version: str | None = None,
                         warn_times: list[int] = None, announce: bool | None = True,
                         actor: str | None = None):
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "dcs_update",
            "params": {
                "warn_times": warn_times,
                "branch": branch or "",
                "version": version or "",
                "announce": announce,
                "actor": actor
            }
        }, node=self.name, timeout=600)

    @override
    async def dcs_repair(self, warn_times: list[int] = None, slow: bool | None = False,
                         check_extra_files: bool | None = False):
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "dcs_repair",
            "params": {
                "warn_times": warn_times,
                "slow": slow,
                "check_extra_files": check_extra_files
            }
        }, node=self.name, timeout=600)

    @override
    @cache_with_expiration(expiration=60)
    async def get_dcs_branch_and_version(self) -> tuple[str, str]:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "get_dcs_branch_and_version"
        }, node=self.name, timeout=timeout)

    @override
    async def handle_module(self, what: str, module: str) -> int:
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "handle_module",
            "params": {
                "what": what,
                "module": module
            }
        }, node=self.name, timeout=3600)

    @override
    @cache_with_expiration(expiration=60)
    async def get_installed_modules(self) -> list[str]:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "get_installed_modules"
        }, node=self.name, timeout=timeout)

    @override
    @cache_with_expiration(expiration=60)
    async def get_available_modules(self) -> list[str]:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "get_available_modules"
        }, node=self.name, timeout=timeout)

    @override
    @cache_with_expiration(expiration=60)
    async def get_available_dcs_versions(self, branch: str) -> list[str] | None:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "get_available_dcs_versions",
            "params": {
                "branch": branch
            }
        }, node=self.name, timeout=timeout)

    @override
    @cache_with_expiration(expiration=60)
    async def get_latest_version(self, branch: str) -> str | None:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "get_latest_version",
            "params": {
                "branch": branch
            }
        }, node=self.name, timeout=timeout)

    @override
    async def is_dcs_update_available(self) -> str | None:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "is_dcs_update_available"
        }, node=self.name, timeout=timeout)

    @override
    async def dcs_update_in_progress(self) -> bool:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "dcs_update_in_progress"
        }, node=self.name, timeout=timeout)

    @override
    async def shell_command(self, cmd: str, timeout: int = 60) -> tuple[str, str] | None:
        _timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "shell_command",
            "params": {
                "cmd": cmd,
                "timeout": timeout
            }
        }, timeout=timeout + _timeout, node=self.name)

    @override
    async def read_file(self, path: str) -> bytes | int:
        timeout = 60 if not self.slow_system else 120
        data = await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "read_file",
            "params": {
                "path": path
            }
        }, timeout=timeout, node=self.name)
        async with self.apool.connection() as conn:
            cursor = await conn.execute("SELECT data FROM files WHERE id = %s", (data, ), binary=True)
            file = (await cursor.fetchone())[0]
            await conn.execute("DELETE FROM files WHERE id = %s", (data, ))
        return file

    @override
    async def read_file_window(self, path: str, *, length: int, offset: int | None = None,
                               behind: int | None = None) -> tuple[bytes, int, int | float]:
        """A WINDOW of a REMOTE node's file plus its size and identity (see :meth:`Node.read_file_window`).

        The same one-shot ``files`` drop-box transport :meth:`read_file` uses: the agent writes ONLY
        the window into the row and answers with ``(row id, size, identity)``; this side reads the row,
        deletes it and returns ``(bytes, size, identity)`` — so the caller never sees the transport. The
        failures (an offline/unknown node, a missing file, permission denied, no answer in time) are the
        read path's own and are raised, not swallowed.

        The window's ``length`` ceiling lives on the agent (``NODE_READ_WINDOW_MAX_BYTES``, enforced by
        ``NodeImpl.read_file_window``), so an over-long request is clamped there and the window that
        travels back is bounded whatever this side sends.
        """
        timeout = 60 if not self.slow_system else 120
        result = await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "read_file_window",
            "params": {
                "path": path,
                "length": length,
                "offset": offset,
                "behind": behind
            }
        }, timeout=timeout, node=self.name)
        if (not isinstance(result, (tuple, list)) or len(result) != 3
                or not isinstance(result[0], int)):
            # an agent that answered a failure code (an int) or anything else is not content
            raise ValueError(f"Node '{self.name}' answered read_file_window with {result!r}.")
        row_id, size, identity = result
        async with self.apool.connection() as conn:
            cursor = await conn.execute("SELECT data FROM files WHERE id = %s", (row_id,),
                                        binary=True)
            row = await cursor.fetchone()
            await conn.execute("DELETE FROM files WHERE id = %s", (row_id,))
        data = row[0] if row and row[0] is not None else b""
        return bytes(data), int(size), identity

    @override
    async def write_file(self, target: str, source: str | int, overwrite: bool = False) -> UploadStatus:
        timeout = 60 if not self.slow_system else 120
        if not target.startswith('http'):
            async with self.apool.connection() as conn:
                cursor = await conn.execute("""
                    INSERT INTO files (guild_id, name, data)
                    VALUES (%s, %s, %s)
                    RETURNING id
                """, (self.guild_id, target, psycopg.Binary(Path(source).read_bytes())))
                source = (await cursor.fetchone())[0]

        data = await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "write_file",
            "params": {
                "target": target,
                "source": source,
                "overwrite": overwrite
            }
        }, timeout=timeout, node=self.name)
        return UploadStatus(data)

    @override
    @cache_with_expiration(expiration=60)
    async def list_directory(self, path: str, *, pattern: str | list[str] = '*',
                             order: SortOrder = SortOrder.DATE,
                             is_dir: bool = False, ignore: list[str] = None, traverse: bool = False
                             ) -> tuple[str, list[str]]:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "list_directory",
            "params": {
                "path": path,
                "pattern": pattern,
                "order": order.value,
                "is_dir": is_dir,
                "ignore": ignore,
                "traverse": traverse
            }
        }, node=self.name, timeout=timeout)

    @override
    async def list_files(self, path: str, *, pattern: str | list[str] = '*'
                         ) -> list[tuple[str, int, float]]:
        """The FILES matching *pattern* on a REMOTE node, each as ``(path, size, mtime)``, NEWEST FIRST.

        The remote half of :meth:`Node.list_files`: the same RPC the rest of this proxy uses,
        answered by the agent's own :meth:`NodeImpl.list_files`. The reply is normalised to a list of
        ``(path, size, mtime)`` triples, so a caller sees the same shape whether the node is local or
        remote. NOT cached: a download list must reflect a just-rotated log, so the route re-enumerates
        fresh each time it resolves an artifact.
        """
        timeout = 60 if not self.slow_system else 120
        result = await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "list_files",
            "params": {
                "path": path,
                "pattern": pattern
            }
        }, node=self.name, timeout=timeout)
        if not isinstance(result, (list, tuple)):
            raise ValueError(f"Node '{self.name}' answered list_files with {result!r}.")
        entries: list[tuple[str, int, float]] = []
        for entry in result:
            if not isinstance(entry, (list, tuple)) or len(entry) != 3:
                continue
            name, size, mtime = entry
            entries.append((str(name), int(size), float(mtime)))
        return entries

    @override
    async def disk_space(self, path: str) -> tuple[int, int]:
        """``(total, free)`` of the filesystem holding *path* on a REMOTE node.

        The remote half of :meth:`Node.disk_space`: the agent measures the disk the path REALLY
        lives on, which no other process can answer. NOT cached — free space is a fact of the
        moment, and a cached figure would tell an operator there is room where there is none.
        """
        timeout = 60 if not self.slow_system else 120
        result = await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "disk_space",
            "params": {
                "path": path
            }
        }, node=self.name, timeout=timeout)
        if not isinstance(result, (list, tuple)) or len(result) != 2:
            raise ValueError(f"Node '{self.name}' answered disk_space with {result!r}.")
        total, free = result
        return int(total), int(free)

    @override
    async def disk_usage(self) -> list[dict]:
        """Every FIXED drive of a REMOTE node, each as ``{"drive", "total", "free"}``, TIGHTEST FIRST.

        The remote half of :meth:`Node.disk_usage`: the agent enumerates and measures the drives it
        really has, which no other process can answer. NOT cached here — free space is a fact of the
        moment — and the reply is normalised to plain ``{"drive", "total", "free"}`` dicts of ints,
        so a caller sees one shape whether the node is local or remote. An answer that is not a
        sequence of such dicts is refused rather than half-read.
        """
        timeout = 60 if not self.slow_system else 120
        result = await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "disk_usage",
            "params": {}
        }, node=self.name, timeout=timeout)
        if not isinstance(result, (list, tuple)):
            raise ValueError(f"Node '{self.name}' answered disk_usage with {result!r}.")
        drives: list[dict] = []
        for entry in result:
            if not isinstance(entry, Mapping):
                continue
            try:
                total, free = int(entry["total"]), int(entry["free"])
            except (KeyError, TypeError, ValueError):
                continue
            if total <= 0:
                continue
            drives.append({"drive": str(entry.get("drive") or ""), "total": total,
                           "free": max(0, min(free, total))})
        return drives

    @override
    async def create_directory(self, path: str):
        timeout = 60 if not self.slow_system else 120
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "create_directory",
            "params": {
                "path": path
            }
        }, node=self.name, timeout=timeout)

    @override
    async def remove_file(self, path: str):
        timeout = 60 if not self.slow_system else 120
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "remove_file",
            "params": {
                "path": path
            }
        }, node=self.name, timeout=timeout)

    @override
    async def rename_file(self, old_name: str, new_name: str, *, force: bool | None = False):
        timeout = 60 if not self.slow_system else 120
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "rename_file",
            "params": {
                "old_name": old_name,
                "new_name": new_name,
                "force": force
            }
        }, node=self.name, timeout=timeout)

    @override
    async def rename_server(self, server: Server, new_name: str, update_settings: bool | None = False):
        timeout = 60 if not self.slow_system else 120
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "rename_server",
            "params": {
                "server": server.name,
                "new_name": new_name,
                "update_settings": update_settings
            }
        }, node=self.name, timeout=timeout)

    @override
    async def add_instance(self, name: str, *, template: str = "") -> Instance:
        timeout = 60 if not self.slow_system else 120
        data = await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "add_instance",
            "params": {
                "name": name,
                "template": template
            }
        }, node=self.name, timeout=timeout)
        instance = self.instances.get(name)
        if not instance:
            instance = InstanceProxy(name=data, node=self)
            self.instances[instance.name] = instance
        return instance

    @override
    async def delete_instance(self, instance: Instance, remove_files: bool) -> None:
        timeout = 60 if not self.slow_system else 120
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "delete_instance",
            "params": {
                "instance": instance.name,
                "remove_files": remove_files
            }
        }, node=self.name, timeout=timeout)
        self.instances.pop(instance.name, None)

    @override
    async def rename_instance(self, instance: Instance, new_name: str) -> None:
        timeout = 60 if not self.slow_system else 120
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "rename_instance",
            "params": {
                "instance": instance.name,
                "new_name": new_name
            }
        }, node=self.name, timeout=timeout)

    @override
    @cache_with_expiration(expiration=60)
    async def find_all_instances(self) -> dict[str, str]:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "find_all_instances"
        }, node=self.name, timeout=timeout)

    @override
    async def migrate_server(self, server: Server, instance: Instance):
        timeout = 180 if not self.slow_system else 300
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "migrate_server",
            "params": {
                "server": server.name,
                "instance": instance.name
            }
        }, node=self.name, timeout=timeout)

    @override
    async def bind_server(self, instance_name: str, name: str, channels: dict | None = None) -> None:
        timeout = 60 if not self.slow_system else 120
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "bind_server",
            "params": {
                "instance_name": instance_name,
                "name": name,
                "channels": channels
            }
        }, node=self.name, timeout=timeout)

    @override
    async def unregister_server(self, server: Server) -> None:
        timeout = 60 if not self.slow_system else 120
        await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "unregister_server",
            "params": {
                "server": server.name
            }
        }, node=self.name, timeout=timeout)

    @override
    async def install_plugin(self, plugin: str) -> bool:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "install_plugin",
            "params": {
                "plugin": plugin
            }
        }, node=self.name, timeout=timeout)

    @override
    async def uninstall_plugin(self, plugin: str) -> bool:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "uninstall_plugin",
            "params": {
                "plugin": plugin
            }
        }, node=self.name, timeout=timeout)

    @override
    @async_cache
    async def get_cpu_info(self, used: bool = True, export: bool = False) -> bytes | dict | int:
        timeout = 60 if not self.slow_system else 120
        data = await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "get_cpu_info",
            "params": {
                "used": used,
                "export": export
            }
        }, timeout=timeout, node=self.name)
        if isinstance(data, dict):
            return data
        async with self.apool.connection() as conn:
            cursor = await conn.execute("SELECT data FROM files WHERE id = %s", (data, ), binary=True)
            result = (await cursor.fetchone())[0]
            await conn.execute("DELETE FROM files WHERE id = %s", (data, ))
        if export:
            return json.loads(result)
        return result

    @override
    async def info(self) -> dict:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "info"
        }, timeout=timeout, node=self.name)

    @override
    async def get_config(self) -> dict:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "get_config"
        }, timeout=timeout, node=self.name)

    @override
    async def set_config(self, config: dict) -> dict:
        timeout = 60 if not self.slow_system else 120
        return await self.bus.send_to_node_sync({
            "command": "rpc",
            "object": "Node",
            "method": "set_config",
            "args": [config]
        }, timeout=timeout, node=self.name)

    @override
    async def is_alive(self, timeout: int = 30) -> bool:
        async with self.cpool.connection() as conn:
            query = sql.SQL("""
                SELECT COUNT(*) FROM nodes 
                WHERE guild_id = %s AND node = %s 
                AND last_seen > (NOW() AT TIME ZONE 'UTC' - interval {interval})
            """).format(interval=sql.Literal(f"{timeout} seconds"))
            cursor = await conn.execute(query, (self.guild_id, self.name))
            return (await cursor.fetchone())[0] == 1
