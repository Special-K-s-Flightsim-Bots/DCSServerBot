"""The admin plugin's ``/api/v1`` rows — one row per exposed action.

A row names an action by QUALNAME and declares its HTTP shape; the parameters are derived from the
action's own signature (``core.action_surface.parameters_for``), so a row cannot disagree with the
action it names. Paths are RELATIVE to the transport prefix: no ``/api/v1`` leads a path here.

The rows are REGISTERED rather than decorated (`register_endpoint` + `Endpoint`), which is the same
declaration the shorthand makes — discovery stamps the owner and validates the rows either way.

The LOG rows carry ``Risk.PERSONAL``: a log carries player names, UCIDs and addresses, and the class
supplies both policies — the api-key floor on every network (a plain READ is anonymous on loopback)
and the MCP exclusion (handing one installation's logs to an agent is a decision nobody has taken).
`file` is a PATH SEGMENT of them, hence a required parameter of their action, and the action selects
it by NAME out of a fresh listing of the log's own directory — a name the listing does not carry is
refused before any byte is read.

The NODE rows carry ``Risk.NODE``: the class floor is a JWT on every network, and the class is
MCP-invisible at every level. They answer with the actions' own ``NodeControlResult`` bodies — no
flattening to a single "ok", because ``offline``/``online`` report per-server outcomes. The
concurrency question is the engine's (``_lifecycle``'s in-flight DCS-update guard, and the power
pair's recorded, unioned offline): the transport adds no lock of its own.

Every row carries a tag: it is the group a reader of the generated API document looks the row under,
so the tag is stated per row rather than derived from the module the row lives in.

Nothing is mounted from this module. It is imported by ``discover_endpoints``, which registers the
rows and validates them; a transport builds its routes from ``endpoint_rows()`` afterwards.
"""
from __future__ import annotations

from core.action_surface import Endpoint, Risk, register_endpoint

register_endpoint(Endpoint(
    "GET", "/servers/{server_name}/logs", "list_server_logs", Risk.PERSONAL,
    summary="The DCS log files of one server, newest first.",
    tags=("Logs",)))

register_endpoint(Endpoint(
    "GET", "/servers/{server_name}/logs/{file}", "read_server_log", Risk.PERSONAL,
    summary="The entries of one DCS log file of a server, filtered, bounded and resumable.",
    tags=("Logs",)))

register_endpoint(Endpoint(
    "GET", "/nodes/{node_name}/logs", "list_node_logs", Risk.PERSONAL,
    summary="The bot log files of one node, newest first.",
    tags=("Logs",)))

register_endpoint(Endpoint(
    "GET", "/nodes/{node_name}/logs/{file}", "read_node_log", Risk.PERSONAL,
    summary="The entries of one bot log file of a node, filtered, bounded and resumable.",
    tags=("Logs",)))

# ── the node controls ──────────────────────────────────────────────────────
#
# FOUR actions, no more: the lifecycle trio minus ``upgrade_node`` (an update is a DCS-level change
# with its own guards), and the power pair. ``add_server`` / ``delete_server`` and the extension
# pair stay out of this surface.

register_endpoint(Endpoint(
    "POST", "/nodes/{node_name}/restart", "restart_node", Risk.NODE,
    summary="Restart the bot process on one node; its DCS servers are separate processes and keep "
            "running through it.",
    tags=("Nodes",)))

register_endpoint(Endpoint(
    "POST", "/nodes/{node_name}/offline", "take_node_offline", Risk.NODE,
    summary="Stop every in-service server of one node through the popup chain and mark them "
            "maintenance.",
    tags=("Nodes",)))

register_endpoint(Endpoint(
    "POST", "/nodes/{node_name}/online", "bring_node_online", Risk.NODE,
    summary="Revert exactly the maintenance an offline set and leave the starts to the scheduler.",
    tags=("Nodes",)))

register_endpoint(Endpoint(
    "POST", "/nodes/{node_name}/shutdown", "shutdown_node", Risk.NODE,
    summary="Shut the bot process on one node down; nothing in this API can bring the node back.",
    tags=("Nodes",)))
