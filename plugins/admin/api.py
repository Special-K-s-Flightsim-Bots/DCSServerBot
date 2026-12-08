"""The admin plugin's ``/api/v1`` rows for the LOG reads — one row per exposed action.

A row names an action by QUALNAME and declares its HTTP shape; the parameters are derived from the
action's own signature (``core.action_surface.parameters_for``), so a row cannot disagree with the
action it names. Paths are RELATIVE to the transport prefix: no ``/api/v1`` leads a path here.

The rows are REGISTERED rather than decorated (`register_endpoint` + `Endpoint`), which is the same
declaration the shorthand makes — discovery stamps the owner and validates the rows either way.

`file` is a PATH SEGMENT of the read rows, hence a required parameter of their action, and the
action selects it by NAME out of a fresh listing of the log's own directory — a name the listing
does not carry is refused before any byte is read.

Every row is ``Risk.PERSONAL``: a log carries player names, UCIDs and addresses, and the class
supplies both policies — the api-key floor on every network (a plain READ is anonymous on loopback)
and the MCP exclusion (handing one installation's logs to an agent is a decision nobody has taken).

Every row carries the ``Logs`` tag: it is the group a reader of the generated API document looks a
log read under, so the tag is stated per row rather than derived from the module the row lives in.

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
