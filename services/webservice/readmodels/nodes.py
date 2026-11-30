"""Nodes: the cluster registry the running process holds (``node.all_nodes``), plus the SERVERS
each of them currently carries.

Why ``all_nodes`` rather than the ``nodes`` table: the dashboard is a live-state page and the
question a reader asks is "is that node up right now". ``all_nodes`` is the master's in-process
view (name -> node object, or ``None`` for a node the cluster knows about but has not resolved),
and it is populated by the heartbeat that already decides whether a node is alive. Nothing is
awaited here and no RPC is issued: a status page must not send traffic to the node it is
describing.

A node entry that is ``None`` renders as offline with its counters at 0 rather than vanishing —
"the cluster knows this node and cannot reach it" is the interesting case, not a reason to hide a
row.

— AN OFFLINE NODE'S INSTANCE COUNT IS THE DECLARED ONE. An offline node has no live
registry to read (``all_nodes[name] is None``), so its instance FIGURE used to fall to ``0`` and,
worse, the row then read *"No instances on this node"* — a wrong count and a misleading empty on
the very row a reader uses to reason about a dead node. The count now comes from the ``instances:``
block that node declares in ``nodes.yaml`` (``source.declared_instances``, built once at source
build from the process's loaded config — see ``source.declared_node_instances``), which is exactly
the truth the config holds. A node that genuinely declares none still reads 0, with the note.

THE RULES FOR WHAT THE OFFLINE ROW STILL DOES NOT KNOW (stated, not left to the template):

* the Instances COUNT is the declared total — we know those instances EXIST, not who occupies them;
* the "occupied by" question does not arise HERE, and that is deliberate: no rows are added to
  the Instances table for an offline node (a declared name is a COUNT, never merged into
  ``source.instances``), so there is no per-instance "occupied by" cell for such a node to fill and
  none is guessed. Surfacing an offline node's instances as ROWS — with an unknown binding — is the
  separate residual tracked for §3.1 (an instance is not visible until its node reports it), not
  this change;
* the Servers/Players figures stay ``0`` for an offline node (no live server view exists to count;
  we do not invent servers from declared instances) and the ONLINE/OFFLINE tag is unchanged;
* a LIVE node's row is untouched: its count is its own registry's length, as before.

— A NODE'S DCS FACTS ARE DECLARED + CACHED, NEVER ASKED HERE. ``NodeView.dcs`` is ``None`` for a node
that declares no ``DCS:`` block, and otherwise a :class:`~.model.DcsView` whose presence says "this node
runs DCS" (the configuration) and whose values come from the background poll's cache
(``services/webservice/dcs_update.py``). This module issues no call: an offline node's record carries
the declaration alone, with no version and ``available is None``, so an unreachable node is never
reported as up to date.

— A NODE'S DRIVES ARE CACHED TOO, NEVER ASKED HERE. ``NodeView.storage`` is the node's drive list as
the OTHER background poll last measured it (``services/webservice/storage.py``), or ``None`` when that
cache holds no entry for the node — which is the answer for a node that is offline, was never
measured, or whose last measurement failed. ``None`` renders a dash: no figure, never a zero. The
first render of a node table also STARTS that poll (:func:`services.webservice.storage.ensure_polling`)
— starting a detached loop is not asking a node, and it is what makes the table fill in by itself on
a console nobody has opened before.
"""
from __future__ import annotations

from .access import attr, safe, text
from .model import NO_NODES_MESSAGE, DcsView, DriveView, NodeView

__all__ = ["nodes", "node_views", "dcs_view", "storage_view"]

#: the empty-state copy this module owns
EMPTY_MESSAGE = NO_NODES_MESSAGE


def dcs_view(name, declared, *, live: bool) -> DcsView | None:
    """The DCS facts for *name*: ``None`` when the node declares none, else what the CACHE says.

    *declared* is the map of nodes that declare a DCS installation (``source.declared_dcs``), which is
    the CONFIGURATION answer to "has this node DCS" — never ``node.installation``, which raises on a
    proxy. A name absent from it gets ``None``, so the row claims no installation at all.

    THE VALUES COME FROM THE CACHE ONLY (``dcs_update.entry``, a dict lookup): a render must not ask a
    node, because one slow node would stall the page. An OFFLINE node (``live is False``) is answered
    from the declaration ALONE: it carries the record with empty strings and ``available is None``, so
    its row states that the installation exists without inventing a version or claiming it is current.
    """
    if name not in (declared or {}):
        return None
    if not live:
        return DcsView()
    from .. import dcs_update   # local: readmodels stays import-light, and the cache is process state

    record = safe(lambda: dcs_update.entry(name), None)
    if record is None or not getattr(record, "has_dcs", False):
        return DcsView()
    return DcsView(branch=record.branch, version=record.version, latest=record.latest,
                   available=record.available, checked_at=record.checked_at)


def storage_view(name, *, live: bool) -> tuple[DriveView, ...] | None:
    """Every fixed drive of *name* as the POLL's cache last measured them — or ``None``.

    THE VALUES COME FROM THE CACHE ONLY (``storage.entry``, a dict lookup): a render must not ask a
    node, because one slow node would stall the table. An OFFLINE node (``live is False``) is answered
    ``None`` even when the cache still holds a list from when it was up — nobody has measured it since,
    and a stale figure presented as current is worse than a dash. A node that was never measured, or
    whose last measurement failed, is ``None`` for the same reason: ``storage`` keeps no entry for it.
    """
    if not live:
        return None
    from .. import storage   # local: readmodels stays import-light, and the cache is process state

    return safe(lambda: storage.entry(name), None)


def node_views(entries, servers, declared=None, dcs=None) -> list[NodeView]:
    """Build the node rows from a ``{name: node-or-None}`` mapping and the server views.

    *declared* is the per-node declared instance-name mapping (``source.declared_instances``): it
    backs the count ONLY for a node that is ``None`` (offline). A LIVE node's count is read from its
    own registry, unchanged.

    *dcs* is the per-node DECLARED DCS map (``source.declared_dcs``): it decides whether a row carries
    a :class:`~.model.DcsView` at all. The values inside it come from the poller's cache, never from
    the node (see :func:`dcs_view`).

    Every row's ``storage`` is read from the DRIVE poll's cache (see :func:`storage_view`) and is
    ``None`` for an offline node, so a row can never state a figure for a node nobody measured.
    """
    declared = declared or {}
    declarations = dcs or {}
    by_node: dict[str, list] = {}
    for server in servers:
        by_node.setdefault(server.node_name, []).append(server)

    out: list[NodeView] = []
    for name, node in (entries or {}).items():
        key = text(name)
        attached = by_node.get(key, [])
        if node is not None:
            instances = safe(lambda: len(attr(node, "instances", {}) or {}), 0)
        else:
            # offline: what the node DECLARES it carries, never a live node call
            instances = len(tuple(declared.get(key) or ()))
        out.append(NodeView(
            name=key,
            master=bool(attr(node, "master", False)),
            online=node is not None,
            instances=instances or 0,
            servers=len(attached),
            players=sum(server.active_players for server in attached),
            dcs=dcs_view(key, declarations, live=node is not None),
            storage=storage_view(key, live=node is not None),
        ))
    out.sort(key=lambda view: (not view.master, view.name))
    return out


def nodes(source) -> list[NodeView]:
    """The node rows for *source* (empty when the source is not live).

    Also STARTS the drive poll on the running loop (:func:`services.webservice.storage.ensure_polling`)
    — idempotent, detached, and it asks no node: a caller may not await here, and the first render of
    a node table is the earliest moment this process is known to have a loop to poll on.
    """
    from .. import storage   # local: readmodels stays import-light

    storage.ensure_polling()
    return node_views(getattr(source, "nodes", None), _server_views(source),
                      getattr(source, "declared_instances", None),
                      getattr(source, "declared_dcs", None))


def _server_views(source) -> list:
    """The server views for the counters, built through the servers read model.

    Imported inside the function: ``servers.py`` imports this module for nothing, but keeping the
    call local means the two modules can never become an import cycle if either grows a shared
    helper.
    """
    from .servers import servers as server_views
    return safe(lambda: server_views(source), []) or []