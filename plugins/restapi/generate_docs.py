"""Regenerate ``plugins/restapi/API.md`` and the RestAPI tables of ``plugins/restapi/README.md``.

The document is built from the mounted ROUTE TABLE, never from a list of names: the legacy router of
``plugins/restapi/commands.py`` and the ``/api/v1`` mount of ``plugins/restapi/api_v1.py`` are both
built into one throwaway FastAPI application, and every route that application carries becomes one
row of the document. A surface that stops mounting is a section that disappears, which is what
``tests/test_restapi_generate_docs.py`` watches for.

The two mounts need different things from this process:

* the legacy router reads its config block off the plugin instance, so a plugin DOUBLE carries an
  empty ``DEFAULT`` block (every legacy route enabled) and is built without ``__init__`` — the real
  constructor refuses to run without a ``webservice.yaml``;
* the ``/api/v1`` mount is handed the ROWS explicitly. Its default, ``discovered_rows()``, resolves
  the plugin list through the plugin manager, and the double's node carries the four plugin names so
  the hand-written v1 routes (an image, a recording, a mission upload) are mounted from their hooks
  exactly as they are in the bot.

An ``ApiVerifier`` built from an empty config authorises nothing at request time; nothing here serves
a request, so the route table is all this module reads.

Every cell of every table goes through ``_cell``: a ``|`` inside a type (``list[string] | None``), a
parameter shorthand or a description is escaped to ``\\|``, because a GFM table splits the row on an
unescaped pipe — backticks do not protect a cell.

Usage::

    ./venv/bin/python -m plugins.restapi.generate_docs                  # rewrite both files
    ./venv/bin/python -m plugins.restapi.generate_docs --out DIR        # write both into DIR
    ./venv/bin/python -m plugins.restapi.generate_docs -o api.md --no-readme
    ./venv/bin/python -m plugins.restapi.generate_docs -r other/README.md
"""
from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import logging
import sys
import types
import typing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parents[2]

#: The files this generator owns.
API_DOC = REPO_ROOT / "plugins" / "restapi" / "API.md"
README = REPO_ROOT / "plugins" / "restapi" / "README.md"

#: The plugins whose ``api.py`` declares ``/api/v1`` rows in this installation.
DOCS_PLUGINS = ("admin", "mission", "tacview", "userstats")

#: The group order of the document: the tag vocabulary the two surfaces share, then the groups only
#: the legacy surface uses. A tag outside this list is printed after it, alphabetically.
GROUP_ORDER = (
    "Info",
    "Servers",
    "Nodes",
    "Mission",
    "Airbase",
    "Statistics",
    "Replays",
    "Logs",
    "Utilities",
    "Credits",
    "Instance Control",
    "Node Control",
    "Mission Control",
)

#: The heading a row falls under when it states no tag. It is a defect, and the pin refuses it.
UNTAGGED = "Untagged"

SURFACE_V1 = "v1"
SURFACE_LEGACY = "legacy"

#: The verbs a row can carry, in the order a row's methods are printed.
VERBS = ("GET", "POST", "PUT", "DELETE", "PATCH")

#: The scalar names the document prints, and the ones it prints for a bare annotation it cannot name.
SCALARS: dict[Any, str] = {
    str: "string",
    int: "int",
    float: "float",
    bool: "bool",
    bytes: "string",
    dict: "object",
    Any: "any",
}

#: The same names for an annotation that is still a STRING: a module under
#: ``from __future__ import annotations`` hands the transport strings, not types.
STRING_SCALARS: dict[str, str] = {
    "str": "string",
    "int": "int",
    "float": "float",
    "bool": "bool",
    "bytes": "string",
    "dict": "object",
    "datetime": "datetime",
    "Decimal": "string",
    "Any": "any",
}

#: The annotation of a bare container: its element type is unknown, so the document says ``any``.
BARE_CONTAINERS: dict[Any, str] = {
    list: "list[any]",
    set: "set[any]",
    frozenset: "frozenset[any]",
    tuple: "list[any]",
}

#: The scalar spellings of an annotation the document cannot name by class name.
CLASS_ALIASES: dict[str, str] = {"Decimal": "string", "datetime": "datetime", "date": "date"}

#: The annotations that are never a wire parameter: the transport injects them.
FRAMEWORK_TYPES = ("Request", "Response", "WebSocket", "BackgroundTasks", "HTTPConnection")

log = logging.getLogger(__name__)


# ── the mounts ──────────────────────────────────────────────────────────────


class _Node:
    """The node double: the plugin list the mounts discover rows and hooks from."""

    plugins = list(DOCS_PLUGINS)
    master = True
    config_dir = str(REPO_ROOT / "config")


class _DocsPlugin:
    """The plugin double both mounts are built against.

    ``register_routes`` reads ``locals`` (the ``DEFAULT`` block), the application it appends to and
    the two include lists; ``api_v1.install`` reads ``node`` and ``get_config``. Everything else on
    the real plugin belongs to a running bot.
    """

    plugin_name = "restapi"

    def __init__(self, app: Any):
        self.node = _Node()
        self.log = log
        self.locals: dict[str, Any] = {"DEFAULT": {}}
        self.app = app
        self.router = None
        self.bus = None
        self._included: list[Any] = []
        self._included_v1: list[Any] = []

    def get_config(self) -> dict[str, Any]:
        """The plugin's ``DEFAULT`` block — empty, so every route is enabled."""
        return dict(self.locals.get("DEFAULT", {}))


@contextlib.contextmanager
def _legacy_registration() -> Any:
    """Run the legacy route registration without letting it mount the versioned surfaces.

    ``RestAPI.register_routes`` ends by mounting every version the registry exposes, from
    discovery; this generator mounts those surfaces itself, with the rows it hands over, so each
    module's ``install`` is suppressed for the length of the legacy build and restored afterwards.
    The stub covers :data:`plugins.restapi.commands.API_VERSIONS`, so a module added to the registry
    cannot silently drop out of the document.
    """
    from plugins.restapi.commands import API_VERSIONS

    originals = {version: module.install for version, module in API_VERSIONS.items()}
    for module in API_VERSIONS.values():
        setattr(module, "install", lambda *args, **kwargs: [])
    try:
        yield
    finally:
        for version, module in API_VERSIONS.items():
            setattr(module, "install", originals[version])


def _forget_rows() -> None:
    """Drop the registered rows and the plugin ``api`` modules that declare them.

    Registering a row is an IMPORT side effect, so a second discovery in the same process would see
    the modules already imported and register nothing — the rows would silently be absent.
    """
    from core.action_surface import reset_endpoints

    for name in [name for name in sys.modules
                 if name.startswith("plugins.") and name.endswith(".api")]:
        sys.modules.pop(name, None)
    reset_endpoints()


def build_app() -> tuple[Any, Any, tuple[Any, ...]]:
    """One application carrying both surfaces: the legacy router, then the ``/api/v1`` mount.

    Returns the application, the plugin double it was mounted for, and the endpoint rows discovery
    registered — the last is what tells a declared row apart from a hand-written route.
    """
    from fastapi import FastAPI

    from core.action_surface import discover_endpoints
    from core.actions import action_registry, discover_actions, kind_of
    from plugins.restapi import api_v1
    from plugins.restapi.commands import RestAPI
    from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier

    app = FastAPI(title="RestAPI")
    plugin = _DocsPlugin(app)
    # the legacy route table is built by the plugin's own method, on a plugin instance that never
    # ran __init__ (the real constructor demands a webservice.yaml)
    restapi = object.__new__(RestAPI)
    for name, value in vars(plugin).items():
        setattr(restapi, name, value)
    restapi.get_config = lambda *args, **kwargs: {}
    with _legacy_registration():
        restapi.register_routes()

    discover_actions(list(DOCS_PLUGINS))
    _forget_rows()
    rows = discover_endpoints(list(DOCS_PLUGINS), registry=action_registry(), kind_of=kind_of)
    verifier = ApiVerifier(ApiAuthPolicy.from_plugin_config({}), log=log)
    # every module the registry exposes is mounted: the discovered rows are the v1 surface's,
    # a module of another version discovers its own
    from plugins.restapi.commands import API_VERSIONS

    for module in API_VERSIONS.values():
        module.install(app, plugin=restapi, verifier=verifier,
                       rows=rows if module is api_v1 else None)
    return app, restapi, rows


def declared_paths(rows: Sequence[Any]) -> set[tuple[str, str]]:
    """The ``(method, path)`` of every route that is backed by an endpoint ROW.

    A v1 mount carries rows and hand-written routes side by side; only the first kind is declared in
    a plugin's ``api.py``, and the document counts the two apart.
    """
    from plugins.restapi.api_v1 import PREFIX

    return {(row.method, f"{PREFIX}{row.path}") for row in rows}


# ── the row model ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Param:
    """One wire parameter of one route: what a caller sends, and where it goes."""

    name: str
    type: str
    location: str
    required: bool
    default: str
    description: str
    is_file: bool = False

    def readme_text(self) -> str:
        """The parameter as the summary tables print it: ``name: type``, bracketed when optional."""
        text = f"{self.name}: {self.type}"
        return text if self.required else f"[{text}]"


@dataclass(frozen=True)
class RouteDoc:
    """One mounted route: what the document prints for it."""

    method: str
    path: str
    surface: str
    group: str
    summary: str
    description: str
    params: tuple[Param, ...]
    media_type: str
    response: str
    example: str

    @property
    def key(self) -> tuple[str, str]:
        return self.path, self.method

    def params_text(self) -> str:
        return ", ".join(param.readme_text() for param in self.params)


# ── reading a type ──────────────────────────────────────────────────────────


def _type_text(annotation: Any) -> str:
    """The document's spelling of *annotation* — ``string``, ``list[int]``, ``int | None``."""
    from fastapi import UploadFile

    if annotation is None or annotation is inspect.Parameter.empty:
        return "any"
    if isinstance(annotation, str):
        return STRING_SCALARS.get(annotation, annotation)
    if annotation is UploadFile:
        return "string"
    if annotation in SCALARS:
        return SCALARS[annotation]
    if annotation in BARE_CONTAINERS:
        return BARE_CONTAINERS[annotation]

    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        values = typing.get_args(annotation)
        return "string" if all(isinstance(value, str) for value in values) else "any"
    if origin is typing.Union or origin is types.UnionType:
        args = typing.get_args(annotation)
        named = [_type_text(arg) for arg in args if arg is not type(None)]
        text = " | ".join(named)
        return f"{text} | None" if len(named) < len(args) else text
    if origin in (list, set, frozenset, typing.Sequence):
        args = typing.get_args(annotation)
        name = {set: "set", frozenset: "frozenset", typing.Sequence: "list"}.get(origin, "list")
        if origin is set:
            name = "set"
        return f"{name}[{_type_text(args[0]) if args else 'any'}]"
    if origin in (dict, typing.Mapping):
        args = typing.get_args(annotation)
        if len(args) == 2:
            return f"dict[{_type_text(args[0])}, {_type_text(args[1])}]"
        return "object"
    if origin is not None:
        args = typing.get_args(annotation)
        inner = ", ".join(_type_text(arg) for arg in args) if args else "any"
        return f"{getattr(origin, '__name__', 'object')}[{inner}]"
    if inspect.isclass(annotation):
        return CLASS_ALIASES.get(annotation.__name__, annotation.__name__)
    return str(annotation).replace("typing.", "")


def _unwrap(annotation: Any) -> tuple[Any, Any]:
    """``(base type, FastAPI marker)`` for a parameter annotated ``Annotated[T, Query(...)]``."""
    if typing.get_origin(annotation) is typing.Annotated:
        args = typing.get_args(annotation)
        return args[0], (args[1] if len(args) > 1 else None)
    return annotation, None


def _path_params(path: str) -> tuple[str, ...]:
    """The ``{name}`` segments of *path*, in order."""
    names: list[str] = []
    for piece in path.split("{")[1:]:
        name = piece.split("}", 1)[0]
        if name:
            names.append(name)
    return tuple(names)


# ── reading a route ─────────────────────────────────────────────────────────


def _is_upload(annotation: Any) -> bool:
    """Whether *annotation* is (or contains) an ``UploadFile`` — a file part of a form body."""
    from fastapi import UploadFile

    if annotation is UploadFile:
        return True
    return any(_is_upload(arg) for arg in typing.get_args(annotation))


def _location(param: inspect.Parameter, marker: Any,
              path_names: tuple[str, ...]) -> tuple[str, bool]:
    """``(where the value goes, whether it is a file)`` for one parameter."""
    from fastapi.params import Body, Cookie, Form, Header

    if param.name in path_names:
        return "path", False
    if isinstance(marker, Form):
        return "form", _is_upload(param.annotation)
    if isinstance(marker, Body):
        return "body", False
    if isinstance(marker, Header):
        return "header", False
    if isinstance(marker, Cookie):
        return "cookie", False
    return "query", False


def _default_of(param: inspect.Parameter) -> Any:
    """The declared default of *param*, with FastAPI's markers unwrapped; ``None`` when required."""
    value = param.default
    is_required = getattr(value, "is_required", None)
    if callable(is_required):
        return None if is_required() else getattr(value, "default", None)
    if value is inspect.Parameter.empty:
        return None
    return value


def _default_text(value: Any) -> str:
    """The Default column of *value*: ``-`` for no default, else the value as a code span."""
    if value is None:
        return "-"
    if isinstance(value, str):
        return f"`{value!r}`"
    return f"`{value}`"


def _params_of(route: Any) -> tuple[Param, ...]:
    """Every wire parameter of *route*, in the action's own order."""
    endpoint = getattr(route, "endpoint", None)
    if endpoint is None:
        return ()
    try:
        signature = inspect.signature(endpoint)
    except (TypeError, ValueError):
        return ()
    path_names = _path_params(route.path)
    params: list[Param] = []
    for name, param in signature.parameters.items():
        annotation, marker = _unwrap(param.annotation)
        if marker is None:
            from fastapi.params import FieldInfo

            if isinstance(param.default, FieldInfo):
                marker = param.default
        named = annotation if isinstance(annotation, str) else getattr(annotation, "__name__", "")
        if named in FRAMEWORK_TYPES:
            continue
        if name == "ctx" or param.kind in (inspect.Parameter.VAR_POSITIONAL,
                                           inspect.Parameter.VAR_KEYWORD):
            continue
        location, is_file = _location(param, marker, path_names)
        default = _default_of(param)
        required = getattr(param.default, "is_required", None)
        is_required = bool(required()) if callable(required) else param.default is inspect.Parameter.empty
        description = (getattr(marker, "description", None) or "").strip()
        if not description:
            description = name.replace("_", " ").title()
        params.append(Param(
            name=name,
            type=_type_text(annotation),
            location=location,
            required=is_required,
            default=_default_text(default),
            description=description,
            is_file=is_file,
        ))
    return tuple(params)


def _media_type(params: tuple[Param, ...]) -> str:
    """The content type a route's body carries, or ``""`` when it carries none."""
    if any(param.is_file for param in params):
        return "multipart/form-data"
    if any(param.location == "form" for param in params):
        return "application/x-www-form-urlencoded"
    if any(param.location == "body" for param in params):
        return "application/json"
    return ""


def _response_name(route: Any) -> str:
    """The declared response model of *route*, as the document prints it."""
    model = getattr(route, "response_model", None)
    if model is None or model is Any:
        return ""
    origin = typing.get_origin(model)
    if origin in (list, typing.Sequence):
        args = typing.get_args(model)
        return f"list[{_type_text(args[0]) if args else 'any'}]"
    if origin in (typing.Union, types.UnionType):
        # a union's printable spelling differs by Python version (``Union`` on 3.14, ``str | None``
        # on 3.11), so render it through the same type reader the parameters use
        return _type_text(model)
    return getattr(model, "__name__", None) or _type_text(model)


def _declared_example(model: Any) -> Any:
    """The example a model declares, or ``None``."""
    extra = getattr(model, "model_config", {}) or {}
    declared = extra.get("json_schema_extra") if isinstance(extra, dict) else None
    if isinstance(declared, dict):
        return declared.get("example")
    return None


def _example_text(route: Any) -> str:
    """The JSON block the document prints for *route*'s answer, or ``""``."""
    model = getattr(route, "response_model", None)
    if model is None or model is Any:
        return ""
    origin = typing.get_origin(model)
    if origin in (list, typing.Sequence):
        args = typing.get_args(model)
        model = args[0] if args else None
        wrapper = True
    else:
        wrapper = False
    example = _declared_example(model) if model is not None else None
    if example is None:
        return ""
    if wrapper:
        example = [example]
    return json.dumps(example, indent=2, sort_keys=True, default=str, ensure_ascii=False)


def _mounted_routes(app: Any) -> list[Any]:
    """Every mounted API route of *app*, whichever shape this FastAPI's include appends.

    On the pinned FastAPI ``app.include_router`` appends ONE wrapper whose routes stay inside it, so
    a walk of ``app.routes`` alone finds nothing; on other versions it appends a copy per route. Both
    shapes answer a route object carrying ``path``/``methods``/``endpoint``, which is all this module
    reads.
    """
    from fastapi.routing import APIRoute

    found: list[Any] = []

    def walk(routes: Any) -> None:
        for route in routes or ():
            if isinstance(route, APIRoute):
                found.append(route)
                continue
            candidates = getattr(route, "effective_candidates", None)
            if not callable(candidates):
                continue
            for candidate in candidates():
                if isinstance(candidate, APIRoute):
                    found.append(candidate)
                elif callable(getattr(candidate, "effective_candidates", None)):
                    walk([candidate])
                elif isinstance(getattr(candidate, "original_route", None), APIRoute):
                    found.append(candidate)

    walk(app.routes)
    return found


def collect_routes(app: Any) -> list[RouteDoc]:
    """Every route *app* carries, as the document's rows."""
    from plugins.restapi.api_v1 import PREFIX

    rows: list[RouteDoc] = []
    for route in _mounted_routes(app):
        params = _params_of(route)
        surface = SURFACE_V1 if route.path.startswith(PREFIX) else SURFACE_LEGACY
        tags = tuple(getattr(route, "tags", ()) or ())
        group = tags[0] if tags else UNTAGGED
        for method in sorted((verb for verb in (route.methods or ()) if verb in VERBS),
                             key=VERBS.index):
            rows.append(RouteDoc(
                method=method,
                path=route.path,
                surface=surface,
                group=group,
                summary=(getattr(route, "summary", "") or "").strip(),
                description=(inspect.cleandoc(route.description) if route.description else "").strip(),
                params=params,
                media_type=_media_type(params),
                response=_response_name(route),
                example=_example_text(route),
            ))
    return rows


# ── the groups ──────────────────────────────────────────────────────────────


def group_order(rows: list[RouteDoc]) -> list[str]:
    """The document's group headings, in the fixed order, then any tag outside it."""
    seen = {row.group for row in rows}
    ordered = [group for group in GROUP_ORDER if group in seen]
    ordered.extend(sorted(seen - set(GROUP_ORDER)))
    return ordered


def group_rows(rows: list[RouteDoc]) -> dict[str, list[RouteDoc]]:
    """``{group: its rows}``, each list ordered by path then verb."""
    grouped: dict[str, list[RouteDoc]] = {}
    for row in rows:
        grouped.setdefault(row.group, []).append(row)
    for group_rows_ in grouped.values():
        group_rows_.sort(key=lambda row: (row.path, VERBS.index(row.method)
                                          if row.method in VERBS else len(VERBS)))
    return grouped


# ── rendering ───────────────────────────────────────────────────────────────


def _anchor(text: str) -> str:
    """GitHub's anchor for a heading: lower case, spaces to hyphens, punctuation dropped."""
    kept = [char for char in text.lower() if char.isalnum() or char in " -"]
    return "".join(kept).replace(" ", "-")


def _cell(text: str) -> str:
    """*text* as one markdown table cell: pipes escaped and newlines folded to spaces.

    A GFM table splits a row on every unescaped pipe, inside a code span too, so a union type
    (``list[string] | None``) or a description carrying one would otherwise spill into the columns
    beside it. ``\\|`` renders as a literal pipe and keeps the row on its cell count.
    """
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


def _summary_table(rows: list[RouteDoc]) -> list[str]:
    """The Summary Overview table: one line per row, by path."""
    lines = ["| API | Method | Surface | Parameters | Description |",
             "|-----|--------|---------|------------|-------------|"]
    for row in sorted(rows, key=lambda row: (row.path, VERBS.index(row.method))):
        lines.append(f"| {_cell(row.path)} | {row.method} | {row.surface} | "
                     f"{_cell(row.params_text())} | {_cell(row.description)} |")
    return lines


def _endpoint_block(row: RouteDoc) -> list[str]:
    """One endpoint's ``###`` section."""
    lines = [f"### `{row.method}` `{row.path}`", "",
             f"**Surface:** {row.surface}", ""]
    if row.summary:
        lines.extend([f"**Summary:** {row.summary}", ""])
    if row.description and row.description != row.summary:
        lines.extend([f"**Description:** {row.description}", ""])
    if row.params:
        lines.extend(["#### Parameters", "",
                      "| Name | Type | In | Required | Default | Description |",
                      "|------|------|----|----------|---------|-------------|"])
        for param in row.params:
            required = "**Yes**" if param.required else "No"
            lines.append(f"| `{_cell(param.name)}` | `{_cell(param.type)}` | {param.location} | "
                         f"{required} | {_cell(param.default)} | {_cell(param.description)} |")
        lines.append("")
    if row.media_type:
        lines.extend([f"**Request Body Content-Type:** `{row.media_type}`", ""])
    if row.response:
        lines.extend([f"**Response:** `{row.response}`", ""])
    if row.example:
        lines.extend(["#### Response Example", "", "```json", row.example, "```", ""])
    lines.extend(["---", ""])
    return lines


def _machine_api_section(rows: list[RouteDoc], declared: set[tuple[str, str]]) -> list[str]:
    """The ``## Machine API v1`` heading and the contract every v1 route shares."""
    v1 = [row for row in rows if row.surface == SURFACE_V1]
    declarations = sum(1 for row in v1 if (row.method, row.path) in declared)
    return [
        "## Machine API v1",
        "",
        "`/api/v1` is the machine surface: one HTTP route per endpoint row. The prefix is fixed — a "
        "`prefix:` in the plugin config moves the legacy routes and never these.",
        "",
        "A row declares no parameters: `{name}` segments of the path are path parameters, every other "
        "parameter of a `GET` is a query parameter, and every other parameter of a write is a JSON "
        "body field. An answer is the envelope `{\"status\", \"message\", \"code\", **data}`: `status` "
        "is `ok` or `error`, `code` is present only when the action seam itself refused or failed, "
        "and the action's own fields ride beside them.",
        "",
        f"{len(v1)} routes: {declarations} declared endpoint rows and {len(v1) - declarations} "
        "hand-written routes for the answers a row cannot carry (a file, an image, a multipart body). "
        "Both kinds are marked `v1` in the Surface column; the groups that hold only legacy rows "
        "follow them.",
        "",
        "Who may call a route is `max(the risk class's floor, the configured policy)`: a `read` row "
        "needs nothing on a network the operator left open, every other mounted class needs an API "
        "key on every network, and a configured policy can raise a floor but never lower one.",
        "",
        "---",
        "",
    ]


def render_api_doc(rows: list[RouteDoc], app: Any, declared: set[tuple[str, str]]) -> str:
    """The whole ``API.md`` document, from the rows and the application they were read off."""
    ordered = group_order(rows)
    grouped = group_rows(rows)
    legacy = sum(1 for row in rows if row.surface == SURFACE_LEGACY)
    v1 = sum(1 for row in rows if row.surface == SURFACE_V1)

    lines = [
        "# RestAPI Endpoints Documentation",
        "",
        "This documentation is automatically generated from the mounted route table "
        "(`plugins/restapi/generate_docs.py`). It covers both surfaces: `/api/v1`, the machine API, "
        "and the legacy routes.",
        "",
        "> [!WARNING]",
        "> The legacy surface (`/instance/...`, `/airbase`, `/stats`, ...) is **deprecated**. It is "
        "kept because clients exist that call it, and it will shrink rather than grow; new work "
        "belongs on `/api/v1`.",
        "",
        f"{len(rows)} routes: {v1} on `/api/v1`, {legacy} legacy.",
        "",
        "## Table of Contents",
        "",
    ]
    lines.extend(f"- [{group}](#{_anchor(group)})" for group in ordered)
    lines.extend(["- [Schema Models Reference](#schema-models-reference)", ""])

    lines.extend(_machine_api_section(rows, declared))
    lines.extend(["## Summary Overview", ""])
    lines.extend(_summary_table(rows))
    lines.extend(["", "---", ""])

    for group in ordered:
        lines.extend([f"## {group}", ""])
        for row in grouped[group]:
            lines.extend(_endpoint_block(row))
    lines.extend(_schema_reference(app))
    return "\n".join(lines).rstrip("\n") + "\n"


# ── the schema reference ────────────────────────────────────────────────────


def _models_of(app: Any) -> dict[str, Any]:
    """``{model name: model}`` for every response model the document can describe.

    A v1 row's response model is the generated envelope (``{status, message, code}`` and the action's
    own keys pass through), so it is documented where it is named and not as a table: the envelope is
    one shape, stated once.
    """
    found: dict[str, Any] = {}
    pending: list[Any] = []
    for route in _mounted_routes(app):
        model = getattr(route, "response_model", None)
        if model is None:
            continue
        origin = typing.get_origin(model)
        if origin in (list, typing.Sequence):
            args = typing.get_args(model)
            pending.extend(args)
        else:
            pending.append(model)
    while pending:
        model = pending.pop()
        if not (inspect.isclass(model) and issubclass(model, BaseModel)):
            continue
        name = getattr(model, "__name__", "")
        if not name or name.endswith("Envelope") or name in found:
            continue
        found[name] = model
        for field in getattr(model, "model_fields", {}).values():
            annotation = getattr(field, "annotation", None)
            for candidate in _nested_types(annotation):
                pending.append(candidate)
    return found


def _nested_types(annotation: Any) -> list[Any]:
    """Every model class named anywhere inside *annotation*."""
    if annotation is None:
        return []
    if inspect.isclass(annotation) and issubclass(annotation, BaseModel):
        return [annotation]
    nested: list[Any] = []
    for arg in typing.get_args(annotation):
        nested.extend(_nested_types(arg))
    return nested


def _schema_reference(app: Any) -> list[str]:
    """The model tables at the end of the document."""
    models = _models_of(app)
    if not models:
        return []
    lines = ["## Schema Models Reference", "",
             "The data structures the response models are built from:", ""]
    for name in sorted(models):
        model = models[name]
        lines.extend([f"### `{name}`", "",
                      "| Property | Type | Required | Description |",
                      "|----------|------|----------|-------------|"])
        for field_name, field in getattr(model, "model_fields", {}).items():
            is_required = field.is_required()
            description = (field.description or "").strip()
            if not description:
                nested = _nested_types(field.annotation)
                description = "-" if nested else field_name.replace("_", " ").title()
            lines.append(f"| `{_cell(field.alias or field_name)}` | `{_cell(_type_text(field.annotation))}` | "
                         f"{'**Yes**' if is_required else 'No'} | {_cell(description)} |")
        lines.append("")
        example = _declared_example(model)
        if example is not None:
            lines.extend(["#### Example", "", "```json",
                          json.dumps(example, indent=2, sort_keys=True, default=str,
                                     ensure_ascii=False), "```", ""])
    return lines


# ── the README ──────────────────────────────────────────────────────────────


def render_readme_table(rows: list[RouteDoc]) -> list[str]:
    """The legacy summary table of the README: path, verb, parameters, description.

    Only the legacy rows: this table is the deprecated surface, and the versioned rows carry their
    own section beside it.
    """
    legacy = [row for row in rows if row.surface == SURFACE_LEGACY]
    lines = ["| API | GET / POST | Parameters | Description |",
             "|-----|------------|------------|-------------|"]
    for row in sorted(legacy, key=lambda row: (row.path, VERBS.index(row.method))):
        lines.append(f"| {_cell(row.path)} | {row.method} | {_cell(row.params_text())} | "
                     f"{_cell(row.description)} |")
    return lines


def render_readme_v1_section(rows: list[RouteDoc], declared: set[tuple[str, str]]) -> list[str]:
    """The ``## RestAPI v1`` section: a pointer to the document and the v1 rows by group."""
    v1 = [row for row in rows if row.surface == SURFACE_V1]
    declarations = sum(1 for row in v1 if (row.method, row.path) in declared)
    lines = [
        "## RestAPI v1",
        "",
        f"`/api/v1` serves {len(v1)} routes — {declarations} declared endpoint rows and "
        f"{len(v1) - declarations} hand-written routes for the answers a row cannot carry. The "
        "parameters, the response envelope, the credential floors and the schema of every answer are "
        "documented in [API.md](API.md#machine-api-v1).",
        "",
        "| Group | Method | Path | Parameters | Description |",
        "|-------|--------|------|------------|-------------|",
    ]
    for group in group_order(rows):
        for row in group_rows(rows)[group]:
            if row.surface != SURFACE_V1:
                continue
            lines.append(f"| {_cell(row.group)} | {row.method} | {_cell(row.path)} | "
                         f"{_cell(row.params_text())} | {_cell(row.description)} |")
    return lines


def _section_bounds(lines: list[str], heading: str) -> tuple[int, int]:
    """``(start, end)`` of the section headed *heading*: its heading line to the next ``## ``."""
    start = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index
            break
    if start is None:
        return -1, -1
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("## "):
            end = index
            break
    return start, end


def render_readme(text: str, rows: list[RouteDoc],
                  declared: set[tuple[str, str]]) -> str:
    """*text* with the legacy table refreshed and the v1 section written after it.

    Only the table BLOCK of the legacy section is rewritten — its prose, its note and every other
    section of the file travel through unchanged, which is what keeps the deprecated half stable.
    """
    lines = text.splitlines()
    start, end = _section_bounds(lines, "## RestAPI")
    if start < 0:
        raise SystemExit("README.md carries no '## RestAPI' section to rewrite")
    table_start = next((index for index in range(start, end)
                        if lines[index].startswith("| API |")), -1)
    if table_start < 0:
        raise SystemExit("the '## RestAPI' section carries no summary table")
    table_end = table_start
    while table_end < end and lines[table_end].startswith("|"):
        table_end += 1
    refreshed = (lines[:table_start] + render_readme_table(rows) + lines[table_end:])

    start, end = _section_bounds(refreshed, "## RestAPI")
    v1_start, v1_end = _section_bounds(refreshed, "## RestAPI v1")
    if v1_start >= 0:
        refreshed = (refreshed[:v1_start] + render_readme_v1_section(rows, declared) + [""]
                     + refreshed[v1_end:])
    else:
        section = render_readme_v1_section(rows, declared) + [""]
        refreshed = refreshed[:end] + section + refreshed[end:]
    return "\n".join(refreshed).rstrip("\n") + "\n"


# ── main ────────────────────────────────────────────────────────────────────


def generate(out_dir: Path | None = None, api_path: Path | None = None,
             readme_path: Path | None = None,
             write_readme: bool = True) -> tuple[Path, Path | None]:
    """Write the document and the README.

    Defaults: both files into *out_dir* when it is given, else into the plugin directory.
    *api_path* and *readme_path* name FILES and win over the directory; *write_readme* False skips
    the README entirely. An explicit README is refreshed in place when it exists, otherwise it is
    written from the tree's own README.
    """
    app, _plugin, registered = build_app()
    declared = declared_paths(registered)
    rows = collect_routes(app)
    keys = [(row.method, row.path) for row in rows]
    duplicated = sorted({key for key in keys if keys.count(key) > 1})
    if duplicated:
        raise SystemExit(f"the mounts produced a duplicated route: {duplicated}")
    if api_path is None:
        api_path = (out_dir / "API.md") if out_dir else API_DOC
    api_path.parent.mkdir(parents=True, exist_ok=True)
    api_path.write_text(render_api_doc(rows, app, declared), encoding="utf-8", newline="\n")
    if not write_readme:
        return api_path, None
    if readme_path is None:
        readme_path = (out_dir / "README.md") if out_dir else README
    readme_path.parent.mkdir(parents=True, exist_ok=True)
    source = readme_path if readme_path.is_file() else README
    readme_path.write_text(render_readme(source.read_text(encoding="utf-8"), rows, declared),
                           encoding="utf-8", newline="\n")
    return api_path, readme_path


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser(
        description="Regenerate the RestAPI documentation.",
        epilog="--output and --readme name FILES; --out names a DIRECTORY both files are written "
               "into. --output wins over --out for the API file, --readme wins over the directory "
               "for the README.")
    parser.add_argument("--out", type=Path, default=None, metavar="DIR",
                        help="directory to write API.md and README.md into")
    parser.add_argument("-o", "--output", type=Path, default=None, metavar="PATH",
                        help="write the API markdown to this file instead of "
                             "plugins/restapi/API.md (wins over --out)")
    parser.add_argument("-r", "--readme", type=Path, default=None, metavar="PATH",
                        help="the README to update instead of plugins/restapi/README.md (wins "
                             "over --out)")
    parser.add_argument("--no-readme", action="store_true",
                        help="skip the README update entirely")
    args = parser.parse_args(argv)
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    api_path, readme_path = generate(args.out, api_path=args.output, readme_path=args.readme,
                                     write_readme=not args.no_readme)
    print(f"wrote {api_path}")
    if readme_path is not None:
        print(f"wrote {readme_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
