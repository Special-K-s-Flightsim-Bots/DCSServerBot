"""The console's CACHED drive list — one background pass per node, read by the render.

WHY THIS MODULE EXISTS. The Nodes table states, per node, every fixed drive and the room left on it.
That is a measurement of ANOTHER MACHINE: ``Node.disk_usage()`` is a local partition scan on the node
that answers and an RPC on a remote one. It therefore must NEVER be issued from a page RENDER — every
view would call every node, and one slow node would stall the table (``readmodels/nodes.py``: no RPC
on render). The answer is POLLED off the render path and CACHED here; a render only ever reads this
module's dict lookup, exactly as it reads ``dcs_update.py`` for the DCS version chip.

ONE PASS EVERY :data:`POLL_SECONDS`, over the live nodes of the console's OWN registry
(:func:`console_nodes`, read through ``readmodels.console_source`` — the same source the pages render
from, so the poller and the rows can never disagree about which nodes exist). One call per LIVE node:
``node.disk_usage()``, bounded by :data:`TIMEOUT_SECONDS`. There are no other triggers; free space is
a figure that only moves, and a minute-old one is the right age for a table an operator reads.

THE FAILURE RULE, stated here because it is a choice: a node that RAISES, TIMES OUT or is OFFLINE
keeps **NO entry**. There is no stale-figure fallback and no zero — the cell then renders a dash
("nobody measured it"), which is the only honest answer for a drive whose room is unknown. Keeping the
previous figure would present a minute-old (or hour-old) measurement as current, and a drive that just
filled up is exactly the case the column exists to show. For the same reason an entry is dropped the
moment its node leaves the registry: the row is a dash rather than a memory.

Logging is ONCE PER TRANSITION, as ``dcs_update.py`` does: the first failure of a node logs a warning,
later failures stay quiet until a success clears that node's latch. A node that is off for a day must
not fill the log with one warning a minute.

WHO STARTS IT. :func:`ensure_polling` runs ONE pass when the last one is stale, on the running event
loop, and is idempotent (a pass already in flight is found and reused). It is called from the read
model that builds the node rows, because a read model is given no startup hook of its own; it performs
NO node call itself — the pass is detached, so the render reads whatever the cache holds at that
instant. The first render after a boot therefore shows dashes and the table fills in a moment later.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

from .readmodels.model import DriveView

log = logging.getLogger(__name__)

__all__ = ["POLL_SECONDS", "TIMEOUT_SECONDS", "StorageCache", "StoragePoller", "CACHE", "POLLER",
           "console_nodes", "entry", "snapshot", "record", "forget", "reset", "ensure_polling"]

#: how often one pass measures every live node. A minute is the age the Nodes table tolerates, and
#: one call per node a minute is nothing beside the heartbeat the cluster already runs.
POLL_SECONDS = 60

#: how long ONE node's answer is waited for. A node that does not answer inside it is a node with no
#: figure in this pass (the failure rule above) — one unreachable host must not hold the sweep.
TIMEOUT_SECONDS = 30


class StorageCache:
    """The process's cached drive lists, keyed by node name — behind one lock.

    PROCESS state, deliberately: the poller writes it and every render reads it, and a per-request
    copy would be a second answer that drifts. The lock keeps a read from seeing a half-written
    mapping while the poller replaces an entry.

    An entry is ``tuple[DriveView, ...]`` — the drives TIGHTEST FIRST, built here from the node's own
    numbers so the render does no arithmetic. A node with NO entry is the failure rule's answer, and
    is the only state that renders a dash.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[DriveView, ...]] = {}
        #: nodes whose LAST pass failed — the "log once per transition" latch
        self._failed: set[str] = set()

    def reset(self) -> None:
        """Drop every cached drive list and every failure latch (the tests' seam)."""
        with self._lock:
            self._entries.clear()
            self._failed.clear()

    def snapshot(self) -> dict[str, tuple[DriveView, ...]]:
        """A COPY of the cache, never the live mapping — a reader cannot mutate it."""
        with self._lock:
            return dict(self._entries)

    def entry(self, node_name: str) -> tuple[DriveView, ...] | None:
        """The cached drives of *node_name* (tightest first), or ``None`` when it has no entry."""
        with self._lock:
            return self._entries.get(str(node_name))

    def record(self, node_name: str, drives) -> tuple[DriveView, ...]:
        """Store *drives* for *node_name* and clear its failure latch (the success path's write).

        *drives* is the node's own list of ``{"drive", "total", "free"}`` dicts. Entries that cannot
        be read as a positive size are dropped rather than stored as a zero, and the result is sorted
        TIGHTEST FIRST — the primitive already answers in that order, and a cache that re-sorts it
        anyway cannot be wrong about it. An EMPTY result stores an empty tuple, not a guess: a node
        that reports no usable drive states exactly that.
        """
        name = str(node_name).strip()
        views = tuple(sorted(_views(drives), key=lambda drive: drive.free_share))
        with self._lock:
            self._failed.discard(name)
            self._entries[name] = views
        return views

    def forget(self, node_name) -> None:
        """Drop *node_name*'s entry — the node is gone, so nobody measured it.

        No failure is logged: a node that is offline is a state the rows already state, and this
        module's log is for a node that FAILED to answer, not for one that was never asked.
        """
        with self._lock:
            self._entries.pop(str(node_name).strip(), None)

    def _fail(self, node_name: str) -> None:
        """A pass raised or timed out: NO entry for the node, logged once per transition."""
        with self._lock:
            self._entries.pop(node_name, None)
            first = node_name not in self._failed
            self._failed.add(node_name)
        if first:
            log.warning("Storage check for node '%s' failed; its drives are not stated.", node_name)

    async def check(self, node, *, timeout: float = TIMEOUT_SECONDS):
        """Measure ONE node's drives and cache them; ``None`` when nothing could be read.

        The call is the node's OWN API (:meth:`Node.disk_usage`), bounded by *timeout*. Every failure
        — a raise, a timeout, anything unusable — follows the failure rule: the entry is dropped,
        never kept, so the cell renders a dash. A node with no readable name is left alone entirely
        (there is no key to store it under). Returns the views now cached, or ``None``.
        """
        name = _node_name(node)
        if not name:
            return None
        try:
            drives = await asyncio.wait_for(_measure(node), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._fail(name)
            return None
        return self.record(name, drives)


def _node_name(node) -> str:
    """The node's own name, trimmed — ``''`` when there is none to key the cache by."""
    value = getattr(node, "name", "")
    return str(value).strip() if value is not None else ""


async def _measure(node) -> list:
    """The node's drives, through its OWN API — one call, nothing else."""
    return await node.disk_usage()


def _views(drives) -> list[DriveView]:
    """*drives* (``{"drive", "total", "free"}`` dicts) as view records, unusable ones dropped."""
    views: list[DriveView] = []
    for entry in drives or ():
        if not isinstance(entry, dict):
            continue
        try:
            total, free = int(entry["total"]), int(entry["free"])
        except (KeyError, TypeError, ValueError):
            continue
        if total <= 0:
            continue
        views.append(DriveView(drive=str(entry.get("drive") or ""), total=total,
                               free=max(0, min(free, total))))
    return views


#: THE process-wide cache. The background pass writes it; every render reads it, and a test resets it
#: (its own fixture, alongside the console's other stores).
CACHE = StorageCache()


def reset() -> None:
    CACHE.reset()


def snapshot() -> dict[str, tuple[DriveView, ...]]:
    return CACHE.snapshot()


def entry(node_name: str) -> tuple[DriveView, ...] | None:
    return CACHE.entry(node_name)


def record(node_name: str, drives) -> tuple[DriveView, ...]:
    return CACHE.record(node_name, drives)


def forget(node_name) -> None:
    CACHE.forget(node_name)


def console_nodes() -> dict:
    """``{name: node-or-None}`` as the console sees the cluster right now — the poller's work list.

    Read through the SAME source the pages render from (``readmodels.console_source``), so the poller
    and the rows can never disagree about which nodes exist. Nothing is awaited: the live source reads
    the process's own registry. Imported inside the function because ``readmodels`` reaches ``core`` at
    import time through ``..scope`` and this module stays dependency-light.
    """
    from . import readmodels

    source = readmodels.console_source()
    nodes = getattr(source, "nodes", None)
    return dict(nodes) if isinstance(nodes, dict) else {}


class StoragePoller:
    """The background pass: measures every LIVE node, forgets every node that is not.

    ``tick`` is deliberately pure of I/O scheduling: it takes the node mapping, measures the live nodes
    (bounded per node) and returns the names it measured, so a test can drive it with a hand-built
    mapping and no sleeping at all. :func:`ensure_polling` is the only caller that decides WHEN.
    """

    def __init__(self, cache: StorageCache | None = None, *, poll_seconds: float = POLL_SECONDS,
                 timeout_seconds: float = TIMEOUT_SECONDS, clock=time.monotonic) -> None:
        self.cache = cache if cache is not None else CACHE
        self.poll_seconds = poll_seconds
        self.timeout_seconds = timeout_seconds
        self._clock = clock
        #: when the last pass STARTED (a monotonic second), and the names it measured — the freshness
        #: the next pass is judged against, and the one thing a test can read about a pass
        self.measured_at: float | None = None
        self.measured: tuple[str, ...] = ()

    def due(self) -> bool:
        """Whether a pass is due: nothing has run yet, or the last one is older than ``poll_seconds``."""
        return self.measured_at is None or (self._clock() - self.measured_at) >= self.poll_seconds

    def claim(self) -> bool:
        """Reserve this instant for a pass; ``False`` when one already ran recently.

        The stamp is written BEFORE the pass runs, so a pass that takes longer than a tick's own
        interval cannot be started a second time beside itself.
        """
        if not self.due():
            return False
        self.measured_at = self._clock()
        self.measured = ()
        return True

    async def tick(self, nodes) -> tuple[str, ...]:
        """One pass over ``{name: node-or-None}``: measure the live nodes, forget the rest.

        A node whose entry is ``None`` is a node the cluster knows and cannot reach: its cached drives
        are DROPPED (never left behind as a current-looking figure) and no call is made. The returned
        tuple is the names a measurement was ISSUED for, so a test can assert the work without watching
        the cache.
        """
        started = self._clock() if self.measured_at is None else self.measured_at
        measured: list[str] = []
        for name, node in sorted(dict(nodes or {}).items()):
            key = _node_name(node) or str(name).strip()
            if node is None:
                self.cache.forget(key)
                continue
            if await self.cache.check(node, timeout=self.timeout_seconds) is not None:
                measured.append(key)
        self.measured_at = started
        self.measured = tuple(measured)
        return self.measured


#: THE poller this process runs: one instance, so ``due``/``claim`` speak for the whole console.
POLLER = StoragePoller()

#: the loops a pass was started on, so a render cannot start a second one beside a running pass.
_TASKS: dict[asyncio.AbstractEventLoop, asyncio.Task] = {}


def ensure_polling() -> asyncio.Task | None:
    """Run ONE pass if the last one is stale; ``None`` when nothing was started.

    A RENDER CALLS THIS AND NOTHING ELSE: the pass is detached (``create_task``), so the render never
    waits on a node and never sees this module's failures. With no running loop (a sync render in a
    test, an import) the call is a no-op and the cache simply stays as it is.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:                       # pragma: no cover - a page render always has a loop
        return None
    task = _TASKS.get(loop)
    if task is not None and not task.done():
        return task
    if not POLLER.claim():
        return None
    task = loop.create_task(_pass_once())
    _TASKS[loop] = task
    task.add_done_callback(lambda _finished: _TASKS.pop(loop, None))
    return task


async def _pass_once() -> None:
    """One pass, with every failure contained: a sweep that raises must never take the console down."""
    try:
        await POLLER.tick(console_nodes())
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Storage poll: the drive sweep failed.")
