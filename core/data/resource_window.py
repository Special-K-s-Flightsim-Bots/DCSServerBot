"""
The window protocol's state: taking a shared resource, and who has stepped down for it.

Named for the ``resource_window`` table it writes — a window on a **resource**, never a window of a file
(``Node.read_file_window`` is the other sense of "window" in this tree).

What lives here is *taking* and *releasing* a resource, the reading a follower makes to decide whether it may come
back, and the two actions that reading leads to. The stopping itself is the maintenance manager's — never re-implemented
here — because this module owns only *which* servers and *when*; running the installer belongs to the update path.

What this module DOES own is the window's **flag ownership**: the maintenance flags a step-down sets, and therefore the
only ones its restore may clear. It is held in a module-level registry (see :class:`WindowHold`) from step-down until
restore, because nothing in the database says who set a flag.

Two death signals, two different jobs, deliberately not one mechanism used twice:

* the **advisory lock** decides *who* runs the update. It is atomic and it dies with its session, which is what a
  timestamp cannot do: a refresh lags by design, so without the lock two nodes would both read "nobody holds it".
* the holder's **lease** decides *the taker is gone*, and is the signal every follower restores on.

The row is the durable half of the lock: it names who holds the resource, what action and what scope, and it survives the
session that wrote it — which is exactly what a member that was down while the window opened needs. It carries its own
``refreshed`` stamp because the holder's node heartbeat is the wrong liveness signal: the same node's NEXT session writes
that heartbeat again, so a row abandoned by a killed process would read live forever.
"""
from __future__ import annotations

import asyncio
import logging
import time

from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple

from psycopg import AsyncConnection, sql

from core.data.maintenance import ServerMaintenanceManager
from core.data.resources import ResourceRegistry

if TYPE_CHECKING:
    from core.data.impl.nodeimpl import NodeImpl
    from core.data.server import Server

log = logging.getLogger(__name__)

#: How many bytes of the resource hash become the advisory-lock key.
LOCK_KEY_BYTES = 8

#: How often a follower re-reads the window and a taker re-reads the residue while it waits — and how often a taker
#: renews its lease. Well inside the staleness grace, so a live window never reads as abandoned.
POLL_INTERVAL = 2.0

#: How long a taker waits for the other clusters to stand down before it refuses to update. Long enough for a
#: follower's own popup chain (the manager's default warn times), short enough that a stuck cluster is visible.
WINDOW_WAIT = 300.0

#: What the players of a follower's servers are told when a shared installation is taken down.
WINDOW_MESSAGE = "The DCS installation is being updated - this server is going down in {}"


#: ``{(node name, resource id): WindowHold}`` — the maintenance flags one open window owns.
#:
#: Module-level on purpose, for the same reason as ``core.data.maintenance``'s power record: the
#: follower builds a fresh ``ResourceWindowProtocol`` every cycle, so the protocol cannot hold it,
#: and an undeclared attribute on the node dataclass is a landmine for ``__eq__`` and every transport
#: that carries a node object. The window's own consequence, stated plainly: a process that restarts
#: between step-down and restore holds no hold, clears no flag, and says so.
_window_holds: dict[tuple[str, str], "WindowHold"] = {}


@dataclass
class WindowHold:
    """The flag ownership of ONE open window: what it set, and what it stopped.

    ``manager``  the manager that owns the flags of this window (its ``power_on`` clears them);
    ``flagged``  the servers whose ``maintenance`` flag THIS window set — the only ones it may clear;
    ``stopped``  the servers this window stopped — the only ones it may start again.
    """

    manager: ServerMaintenanceManager
    flagged: list[Server] = field(default_factory=list)
    stopped: list[Server] = field(default_factory=list)


def window_hold(node: "NodeImpl", resource_id: str) -> WindowHold | None:
    """The flag ownership this process holds for the window on *resource_id* of *node*, if any.

    Only ever the hold of THIS node object: a stale entry under the same name (another process's window, a
    node rebuilt in tests) belongs to a set of server objects that are not ours to start or to unflag.
    """
    hold = _window_holds.get((str(node.name), str(resource_id)))
    if hold is None or getattr(hold.manager, 'node', None) is not node:
        return None
    return hold


def hold_window(node: "NodeImpl", resource_id: str, manager: ServerMaintenanceManager) -> WindowHold:
    """Start (or continue) recording what this window flags and stops, and return its hold.

    An existing hold is KEPT: a step-down that runs twice for the same window — a cycle whose ack was
    lost, a retried update — unions into what the first one recorded instead of forgetting a flag it
    would then never clear.
    """
    key = (str(node.name), str(resource_id))
    hold = _window_holds.get(key)
    if hold is None or getattr(hold.manager, 'node', None) is not node:
        hold = _window_holds[key] = WindowHold(manager=manager)
    else:
        hold.manager = manager
    return hold


def release_window_hold(node: "NodeImpl", resource_id: str) -> None:
    """Forget this window's hold. Called once it is restored, whatever the outcome of the restore."""
    _window_holds.pop((str(node.name), str(resource_id)), None)


def _recorded(target: list, servers) -> list:
    """Union *servers* into *target* by name — never a duplicate, never a re-order."""
    names = {getattr(server, 'name', None) for server in target}
    for server in servers:
        if getattr(server, 'name', None) not in names:
            target.append(server)
            names.add(getattr(server, 'name', None))
    return target


def lock_key(resource_id: str) -> int:
    """The advisory-lock key of a resource, as a signed int8.

    Advisory locks share one flat namespace, so the key is *derived* from the resource id rather than handed out — and
    eight bytes carry the same collision odds as the id they come from. A collision would cost a window, never
    correctness: the node that finds the lock taken returns without stopping anything.
    """
    return int.from_bytes(bytes.fromhex(resource_id)[:LOCK_KEY_BYTES], 'big', signed=True)


class OpenWindow(NamedTuple):
    """The current window row, plus whether its holder is still alive."""
    holder_guild: int
    holder_node: str
    action: str
    scope: str
    holder_live: bool


class ResourceWindows:
    """One per node. Owns the taker's dedicated connection and reads the window for everybody else."""

    def __init__(self, node: "NodeImpl"):
        self.node = node
        self.log = node.log
        self._held: dict[str, AsyncConnection] = {}
        #: the lease renewal per held resource — the task that keeps the row's own liveness stamp fresh. It has to
        #: die with the window, or a released one would keep renewing a row somebody else now owns.
        self._renewals: dict[str, asyncio.Task] = {}

    @property
    def heartbeat(self) -> int:
        """The cluster's own staleness rule, reused rather than reinvented (see the registry)."""
        return self.node.locals.get('cluster', {}).get('heartbeat', 30)

    def _pool(self):
        if self.node.cpool is None:
            raise RuntimeError("The cluster pool is not initialized: windows are read after init_db().")
        return self.node.cpool

    def holds(self, resource_id: str) -> bool:
        """Whether *this* process is the taker for *resource_id*."""
        return resource_id in self._held

    async def take(self, resource_id: str, action: str, scope: str) -> bool:
        """Try to become the taker for *resource_id*, and say whether this node got it.

        Not granted means this node is a follower that powered off nothing, so there is nothing to undo — the caller
        simply returns.

        :param action: what the window is for, 'update' | 'repair' | 'module'.
        :param scope: what the window may stop, copied from the resource type.
        """
        if resource_id in self._held:
            return True
        cluster_url, _ = self.node.get_database_urls()
        # A DEDICATED connection, deliberately not one from the pool: an advisory lock is session-scoped, and a pooled
        # connection may be handed to someone else or closed by max_idle while the window is still open.
        conn = await AsyncConnection.connect(cluster_url, autocommit=True)
        try:
            cursor = await conn.execute("SELECT pg_try_advisory_lock(%s)", (lock_key(resource_id),))
            row = await cursor.fetchone()
            if not row or not row[0]:
                await conn.close()
                return False
            # The acks belong to one window, so the previous window's must not make this one look already answered.
            await conn.execute("DELETE FROM resource_ack WHERE resource_id = %s", (resource_id,))
            await conn.execute("""
                INSERT INTO resource_window (resource_id, holder_guild, holder_node, action, scope, refreshed)
                VALUES (%s, %s, %s, %s, %s, (now() AT TIME ZONE 'utc'))
                ON CONFLICT (resource_id) DO UPDATE
                SET holder_guild = EXCLUDED.holder_guild, holder_node = EXCLUDED.holder_node,
                    action = EXCLUDED.action, scope = EXCLUDED.scope,
                    started = (now() AT TIME ZONE 'utc'),
                    refreshed = (now() AT TIME ZONE 'utc')
            """, (resource_id, self.node.guild_id, self.node.name, action, scope))
        except Exception:
            # Closing the session is what releases the lock. A grant followed by a failed write would otherwise leave
            # the resource held with no window to show for it — blocking every other cluster for nothing.
            await conn.close()
            raise
        self._held[resource_id] = conn
        self._renewals[resource_id] = asyncio.create_task(self._renew_lease(resource_id, conn))
        return True

    async def _renew_lease(self, resource_id: str, conn: AsyncConnection) -> None:
        """Keep the window row's lease stamp fresh for as long as this process holds the session.

        This is what makes a dead taker visible: nothing else writes the stamp, so a killed process leaves it frozen
        and every other cluster reads the window as closed. Stops on cancellation (a release), on a session that has
        gone away, and when the row is no longer ours — a replacement window must not be kept alive by the old
        holder's task.
        """
        while True:
            await asyncio.sleep(POLL_INTERVAL)
            try:
                cursor = await conn.execute(
                    "UPDATE resource_window SET refreshed = (now() AT TIME ZONE 'utc') "
                    "WHERE resource_id = %s AND holder_guild = %s AND holder_node = %s",
                    (resource_id, self.node.guild_id, self.node.name))
                if not getattr(cursor, 'rowcount', 1):
                    return
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                # Retried on the next tick on purpose: one failed UPDATE is not a reason to give the window up, and
                # if it never succeeds again the row goes stale on its own — which is the honest reading of a
                # process that can no longer prove it is there.
                self.log.warning(f"Could not renew the window on {resource_id}: {ex}")

    async def release(self, resource_id: str) -> None:
        """Give the resource back: remove the row, then drop the session, which releases the lock.

        The row is deleted first on purpose — a follower restores when the row is gone, and the lock must not be free
        while a row still claims somebody holds the resource. The delete names this holder, so a confused process can
        never take away somebody else's window.
        """
        renewal = self._renewals.pop(resource_id, None)
        if renewal is not None:
            # Awaited, not just cancelled: the renewal runs on THIS connection, and psycopg refuses a second command
            # while one is in progress — a release racing its own renewal could fail and leave the row behind.
            renewal.cancel()
            with suppress(asyncio.CancelledError):
                await renewal
        conn = self._held.pop(resource_id, None)
        if conn is None:
            return
        try:
            await conn.execute("""
                DELETE FROM resource_window
                WHERE resource_id = %s AND holder_guild = %s AND holder_node = %s
            """, (resource_id, self.node.guild_id, self.node.name))
        finally:
            await conn.close()

    async def state(self, resource_id: str) -> OpenWindow | None:
        """The window that is open on *resource_id* right now, or ``None``.

        ``holder_live`` is the row's own lease, aged by the cluster's staleness rule: the taker is the only writer of
        that stamp, so a process that died — or one that was restarted and no longer holds the window — stops being
        renewed. Presence alone would keep every follower dark forever, and the holder's node heartbeat is not a
        substitute for the lease: the same node's next session writes it again.

        A follower must read this when it decides to restore, never a value it remembered — a new taker can open a new
        window while the old followers are still down, and they have to stay down.
        """
        async with self._pool().connection() as conn:
            query = sql.SQL("""
                SELECT w.holder_guild, w.holder_node, w.action, w.scope,
                       coalesce(w.refreshed > (NOW() AT TIME ZONE 'UTC' - interval {grace}), FALSE) AS holder_live
                FROM resource_window w
                WHERE w.resource_id = %s
            """).format(grace=sql.Literal(f"{self.heartbeat} seconds"))
            cursor = await conn.execute(query, (resource_id,))
            row = await cursor.fetchone()
            return OpenWindow(*row) if row else None

    async def release_own(self) -> list[tuple[str, str]]:
        """Delete every window row naming THIS node, and name the ``(resource_id, action)`` pairs it dropped.

        For boot and shutdown only — the two moments a process cannot be holding a window it took, because a
        window's advisory lock is session-scoped and the session is gone. A row that survives its holder is residue:
        its lease stops being renewed, but until it is deleted every cluster reading it is looking at a window that
        nobody will ever close. Deleting one while an update is still running would take the other clusters'
        protection away, so the shutdown call site guards it.

        Only ever this node's own rows: the delete is scoped by guild and node name.
        """
        async with self._pool().connection() as conn:
            cursor = await conn.execute("""
                DELETE FROM resource_window
                WHERE holder_guild = %s AND holder_node = %s
                RETURNING resource_id, action
            """, (self.node.guild_id, self.node.name))
            return [(row[0], row[1]) async for row in cursor]

    async def ack(self, resource_id: str) -> None:
        """Record that this node has stepped down for the window that is open now."""
        async with self._pool().connection() as conn:
            await conn.execute("""
                INSERT INTO resource_ack (resource_id, guild_id, node)
                VALUES (%s, %s, %s)
                ON CONFLICT (resource_id, guild_id, node) DO UPDATE SET acked = (now() AT TIME ZONE 'utc')
            """, (resource_id, self.node.guild_id, self.node.name))

    async def acks(self, resource_id: str) -> list[tuple[int, str]]:
        """Every member that has acknowledged the current window, as ``(guild_id, node)``.

        Only ever used to name who is still missing in the taker's log and audit: the count that decides whether the
        installer may run is the members' own ``servers_up``, not this.
        """
        async with self._pool().connection() as conn:
            cursor = await conn.execute("""
                SELECT guild_id, node FROM resource_ack WHERE resource_id = %s ORDER BY guild_id, node
            """, (resource_id,))
            return [(row[0], row[1]) async for row in cursor]

    async def acked(self, resource_id: str) -> bool:
        """Whether THIS node has acknowledged the window that is open now — the follower's "am I done?" flag.

        Per window, because ``take()`` clears every ack: it cannot answer for a window that has already been
        replaced, which is exactly what the follower's re-reading rule needs.
        """
        return (self.node.guild_id, self.node.name) in await self.acks(resource_id)

    async def unack(self, resource_id: str) -> None:
        """Drop this node's acknowledgement again: a node that has restored is owed none.

        Restore is only ever reached with no live window, so no taker is waiting on this row — and leaving it
        behind would keep reading as stepped down, so the next cycle would restore again instead of settling.
        """
        async with self._pool().connection() as conn:
            await conn.execute("""
                DELETE FROM resource_ack WHERE resource_id = %s AND guild_id = %s AND node = %s
            """, (resource_id, self.node.guild_id, self.node.name))


def follower_action(window: OpenWindow | None, stepped_down: bool) -> str:
    """What a follower does right now, from ONE reading of the window: ``step_down`` | ``restore`` | ``idle``.

    A window counts only while its holder is **alive** — the same predicate the start gate uses, and "alive" is its
    lease rather than its presence: a taker that died leaves its row behind forever. And a *new* taker can open a new
    window while the old followers are still down, which is why they re-read rather than remember.
    """
    if window and window.holder_live:
        return 'idle' if stepped_down else 'step_down'
    return 'restore' if stepped_down else 'idle'


class ResourceWindowProtocol:
    """What a node DOES about a window: take its own dependents down, wait, and bring them back.

    The stopping is the maintenance manager's — its popups, its players, its stop — and is never re-implemented here.
    What this class owns is *which* servers, *when*, and the durable record that survives the reboot an update usually
    happens in. Running the installer belongs to the update path, not here.
    """

    def __init__(self, node: "NodeImpl", registry: ResourceRegistry | None = None,
                 windows: ResourceWindows | None = None):
        self.node = node
        self.log = node.log
        self.registry = registry or ResourceRegistry(node)
        self.windows = windows or ResourceWindows(node)

    @staticmethod
    def _running(manager, candidates) -> list:
        """The server objects that may be up right now — the set a mismatch is judged over."""
        return [server for server in candidates if server is not None and manager.in_service(server)]

    def _mismatched(self, resource_id: str, names: set[str], running: list) -> bool:
        """Whether none of this node's running servers is named in the dependents of *resource_id*.

        The rows and the servers are compared by name, and the two names come from different files — the registry
        rows from ``instance.server_name``, the servers from ``serverSettings.lua``. When they still disagree, this
        node cannot act on the window at all: it would stop nothing and then publish 0 to a taker that then starts an
        installer under a live DCS. Every caller reports the mismatch and treats the window as not served.

        A node with nothing running is NOT a mismatch: it has nothing to stop and is simply done.

        Reported ONCE per distinct ``(dependents, running)`` pair and dropped to DEBUG after that: the mismatch is a
        permanent misconfiguration while ``publish`` runs every five seconds, and twelve WARNING lines a minute hide
        everything else in the node log. A change of either set — a server started, a row rewritten — logs again.
        """
        if not running or any(getattr(server, 'name', None) in names for server in running):
            return False
        running_names = frozenset(str(getattr(server, 'name', None)) for server in running)
        message = (f"- Federation name mismatch on {resource_id}: the registered dependents {sorted(names)} match none "
                   f"of this node's running servers {sorted(running_names)}. Nothing can be stepped down until they "
                   f"agree.")
        logged = getattr(self.node, '_mismatch_logged', None)
        if logged is None:
            logged = self.node._mismatch_logged = {}
        key = (frozenset(names), running_names)
        if logged.get(resource_id) == key:
            log.debug(message)
        else:
            logged[resource_id] = key
            self.log.warning(message)
        return True

    async def _path(self, resource_id: str) -> str:
        """The installation path an audit row names: ``resources.path``, never the resource id.

        Read from the registry row so the row says what is on disk rather than which cluster registered it. The read
        is best-effort — a missing row falls back to this node's own installation, and an unreadable one to a phrase —
        because an audit must never be the reason a step-down or a restore fails.
        """
        try:
            path = await self.registry.path(resource_id)
        except Exception as ex:
            log.debug(f"Could not read the path of {resource_id}: {ex}")
            path = None
        return path or getattr(self.node, 'installation', None) or 'the shared installation'

    async def _holding(self, resource_id: str) -> str:
        """Who holds the window and for what, phrased for an audit row. Best-effort for the same reason as ``_path``."""
        try:
            window = await self.windows.state(resource_id)
        except Exception as ex:
            log.debug(f"Could not read the window on {resource_id}: {ex}")
            window = None
        if window is None:
            return "the shared installation window"
        return f"the {window.action} window held by {window.holder_node}"

    async def _audit(self, message: str) -> None:
        """Write ONE audit row for a window action, through the bot service, never raising."""
        from core.data.impl.nodeimpl import send_audit
        await send_audit(self.node, message)

    async def step_down(self, resource_id: str, scope: str = 'server', warn_times: list[int] | None = None) -> int:
        """Stop this node's own dependents on the resource, and record what it actually stopped.

        Only one dependent kind is implemented (``server``); the schema and the window carry the others from day one,
        so a later kind is an addition here rather than a redesign.

        :param warn_times: the popup chain to use. A taker passes the update's own, so a node that would have given
            its players 300 seconds still does; a follower uses the manager's default.
        """
        if scope != 'server':
            self.log.warning(f"A {scope} window on {resource_id} is not implemented yet - nothing stepped down.")
            return 0
        names = {name for _kind, name, _state in await self.registry.dependents(resource_id)}
        manager = ServerMaintenanceManager(self.node, warn_times=warn_times, message=WINDOW_MESSAGE)
        candidates = manager.node_servers()
        running = self._running(manager, candidates)
        if self._mismatched(resource_id, names, running):
            # Not acknowledged, deliberately: a window is never answered by a node that stopped nothing while it is
            # running servers. It publishes its real count instead, so the taker keeps waiting on it.
            await self.registry.set_servers_up(resource_id, len(running))
            return 0
        servers = [server for server in candidates
                   if server is not None and getattr(server, 'name', None) in names]
        if not servers:
            await self.registry.set_servers_up(resource_id, 0)
            await self.windows.ack(resource_id)
            await self._audit(f"stepped down nothing at {await self._path(resource_id)} on node {self.node.name}: "
                              f"no server was in service for {await self._holding(resource_id)}.")
            return 0
        # flag=True: the flag is what tells the scheduler to stay off while the window is open. Without it the
        # master's state loop keeps starting scheduled servers, each start is refused by the start gate, and the
        # scheduler is left in LOADING — which publishes the node as having a server up. The gate stays as the
        # last line of defence, not as the only one.
        down = [server for server in servers if not manager.in_service(server)]
        outcome = await manager.power_off(servers, flag=True, stop=True)
        # The dependents that were already down when the window opened are flagged too: their own schedule must
        # not start them mid-window either. A server that already carried the flag is NOT ours — ``flag_only``
        # leaves it untouched and does not return it, so ``restore`` can never clear a hand-set flag.
        flagged = _recorded(list(outcome.flagged),
                            [server for server in await manager.flag_only(down)
                             if server not in outcome.already_flagged])
        # Everything below is measured over what this operation HANDLED — the servers that were in service when
        # the window opened. Mixing the sets up is how a window starts a server nobody asked to start:
        #   * a server that was already down before the window is NOT ours to start: it is neither recorded
        #     (restore() starts exactly the recorded names, so recording it is the very act that starts it) nor
        #     published as up — it is only flagged, which restore() clears again;
        #   * "went down" is the POST-state test, so a server that refused to stop is never recorded as stepped
        #     down, and it stays visible in the published count — a hopeful 0 there is what would let an update
        #     run under a live server.
        went_down = [server for server in outcome.handled if not manager.in_service(server)]
        still_up = [server for server in outcome.handled if manager.in_service(server)]
        stopped = [str(server.name) for server in went_down if getattr(server, 'name', None)]
        hold = hold_window(self.node, resource_id, manager)
        _recorded(hold.flagged, flagged)
        _recorded(hold.stopped, went_down)
        await self.registry.set_dependents_state(resource_id, 'stepped_down', stopped)
        await self.registry.set_servers_up(resource_id, len(still_up))
        await self.windows.ack(resource_id)
        self.log.info(f"- Stepped down for {resource_id}: {len(went_down)} of {len(outcome.handled)} server(s) stopped.")
        await self._audit(f"stepped down {len(went_down)} of {len(outcome.handled)} DCS server(s) at "
                          f"{await self._path(resource_id)} on node {self.node.name} for "
                          f"{await self._holding(resource_id)}.")
        if still_up:
            self.log.warning(f"- {len(still_up)} server(s) on {resource_id} are still up. The update "
                             f"cannot start while they are.")
        return len(went_down)

    async def restore(self, resource_id: str) -> int:
        """Bring back exactly the dependents this node stopped, and clear exactly the flags this window set.

        The servers come from the table rather than from memory: this node may well have rebooted since it stepped
        down, and whatever it did *not* stop must not be started here. The FLAGS cannot come from the table — nothing
        records who set one — so they come from the window's hold, held in this module from step-down to here. A
        hand-set flag is never in the hold, so it is never cleared and its server is never started (``power_on``'s
        own rule).

        With no hold (this process did not step down, so it owns no flag — a restart between the halves) the fallback
        is the pre-flag behaviour: start exactly the recorded ``stepped_down`` rows, clear nothing, and say so once.
        """
        names = {name for _kind, name, _state in
                 await self.registry.dependents(resource_id, states=('stepped_down',))}
        hold = window_hold(self.node, resource_id)
        try:
            if hold is None:
                self.log.warning(f"- No flag ownership is held for the window on {resource_id}: no maintenance flag "
                                 f"is cleared and only the recorded servers are started.")
                manager = ServerMaintenanceManager(self.node, message=WINDOW_MESSAGE)
                servers = [server for server in manager.node_servers()
                           if server is not None and getattr(server, 'name', None) in names]
                outcome = await manager.power_on(servers, start=servers, skip_running=True)
            else:
                manager = hold.manager
                servers = [server for server in manager.node_servers()
                           if server is not None and getattr(server, 'name', None) in names]
                outcome = await manager.power_on(servers, clear=hold.flagged, start=hold.stopped,
                                                 skip_running=True)
        finally:
            # The hold dies with the window, on every exit path: a flag it recorded and did not clear here must never
            # be cleared by a LATER window that happens to hold the same (node, resource).
            release_window_hold(self.node, resource_id)
        await self.registry.set_dependents_state(resource_id, 'in_service', names)
        # ... and the acknowledgement goes with the record: a restored node is no longer stepped down.
        await self.windows.unack(resource_id)
        await self.registry.set_servers_up(
            resource_id, sum(1 for server in manager.node_servers()
                             if server is not None and manager.in_service(server)))
        if servers:
            self.log.info(f"- {len(outcome.started)} server(s) restored after the window on {resource_id} closed.")
            await self._audit(f"restored {len(outcome.started)} DCS server(s) at {await self._path(resource_id)} on "
                              f"node {self.node.name} after {await self._holding(resource_id)} closed.")
        return len(outcome.started)

    async def wait_for_clear(self, resource_id: str, timeout: float) -> int:
        """Wait until no live member still has a server running on the resource, and return what is left.

        A residue is *returned*, never silently waited out: the installer is not started, and the operator has to know
        whose servers are up. The number is the members' own published sum, so it needs no clock of its own — and it
        cannot see an unreachable member's servers, which is what the pre-flight probe is for.
        """
        deadline = time.monotonic() + timeout
        while True:
            residue = await self.registry.in_service_count(resource_id)
            if residue == 0 or time.monotonic() >= deadline:
                return residue
            await asyncio.sleep(POLL_INTERVAL)

    async def publish(self, resource_id: str) -> int:
        """Publish how many of this node's dependents on the resource are running right now.

        The number every window turns on, and only ever this node's own. Refreshed on every cycle rather than kept
        anywhere else: a count written only when a window opens would still read 0 for a node that has simply been
        running servers all along — and a taker would then update underneath them. Written unconditionally rather than
        diffed in memory, because one small UPDATE per resource per cycle is cheaper than a cache that can go stale
        against a restart.

        When the dependents rows match none of the running servers, the REAL count is published and the mismatch is
        logged: publishing 0 there is the reading that lets an installer start under a live DCS.
        """
        manager = ServerMaintenanceManager(self.node, message=WINDOW_MESSAGE)
        names = {name for _kind, name, _state in await self.registry.dependents(resource_id)}
        running = self._running(manager, manager.node_servers())
        if self._mismatched(resource_id, names, running):
            await self.registry.set_servers_up(resource_id, len(running))
            return len(running)
        count = sum(1 for server in running if getattr(server, 'name', None) in names)
        await self.registry.set_servers_up(resource_id, count)
        return count

    async def follow(self, resource_id: str, scope: str = 'server') -> str:
        """One follower cycle for one resource: publish, read, decide, act. Returns what it did.

        The read and the decision are deliberately in one place — the same predicate decides whether this node steps
        down, comes back, or does nothing, and a second reading somewhere else is how those two get to disagree. What
        it *did* is recorded where it matters (the dependents table), never here, so it outlives this process.

        Publishing first is what makes the count a taker sums trustworthy: every node says how much of its own is
        running, every cycle, whether or not a window exists.
        """
        await self.publish(resource_id)
        window = await self.windows.state(resource_id)
        # "Have I already stepped down?" is asked of this node's own ACK for the window open now, never of the
        # stepped-down record being non-empty: that record is empty BOTH before a step-down and after one that had
        # nothing to stop (a node with 0 servers in service), so reading it as "not done yet" re-runs the whole
        # step-down every cycle for as long as the window is open. The ack is written when a step-down completes and
        # is cleared by every take(), so it answers for exactly the window it belongs to.
        action = follower_action(window, await self.windows.acked(resource_id))
        if action == 'step_down':
            await self.step_down(resource_id, scope)
        elif action == 'restore':
            await self.restore(resource_id)
        return action
