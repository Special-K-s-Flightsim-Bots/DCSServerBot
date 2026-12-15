"""``install_shell(app, node, config)`` — the DCSServerBot admin web UI substrate.

What this module owns, in one place, so nothing else has to:

* the application factory (:func:`create_app`) that attaches the app-level, deny-by-default
  access gate **at construction time** — FastAPI copies application-level dependencies into
  every ``APIRoute`` created afterwards, which is the only way "no capability declaration =
  refused" can hold for routes added later (a per-route dependency cannot express it, and a
  route added before the app-level dependency never sees it);
* the session/cookie middleware (:mod:`services.webservice.session`);
* the ONE asset owner (:meth:`Registrar.register_assets` over ``app.frontend``);
* the template environment (:mod:`services.webservice.templating`);
* the core router include and the registrar itself.

Idempotency and the app's identity
----------------------------------
``WebService`` builds its FastAPI app in ``__init__`` and **again** in ``start()`` whenever
``self.app`` is falsy (``stop()`` sets it to ``None``), and a master/agent switch stops and
re-starts master-only services — so the app object is replaced at runtime and anything
registered in ``__init__`` only is lost after a takeover. ``install_shell`` is therefore called
from ``start()`` (through ``WebService._create_app``) and is idempotent per app object: a second
call returns the registrar it already installed instead of adding a second shell.

Two things make a *new* app object whole rather than merely present: the plugin pages are replayed
from :mod:`services.webservice.contributors` (registrations are recorded when the plugins load, so
this also covers a WebService that started before the plugins did), and mounts are audited
(:func:`services.webservice.permissions.audit_mounts`) so an ungated surface is loud.

``lifespan="off"`` means FastAPI startup/shutdown events never fire on this app; every piece of
shell initialisation happens here, in ``start()``, and never in a ``@app.on_event("startup")``.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.datastructures import MutableHeaders

from . import (auth, contributors, i18n, mount, permissions, redirects, session, sites, templating,
               theme)
from .auth import routes as auth_routes
from .registry import Registrar

__all__ = ["SHELL_ASSET_PATH", "SHELL_STATIC_DIR", "REFUSED_STATUSES", "DEFAULT_CSP",
           "SecurityHeadersMiddleware", "install_security_headers", "create_app", "install_shell",
           "frontend_enabled", "install_refusal_handlers", "refusal_response", "refusal_page",
           "retryable_page"]

log = logging.getLogger(__name__)

#: the shell's asset path: reserved, owned by exactly one frontend (see the registrar docstring)
SHELL_ASSET_PATH = "/static"
SHELL_STATIC_DIR = Path(__file__).parent / "static"

#: the statuses the access gate refuses with. Registered by STATUS through one factory, so a second
#: status cannot grow its own bespoke answer (and the API face stays byte-identical for every one).
#: A PAGE for the browser, JSON for the caller that reads it. 403 is the definitive refusal; 404 is a
#: dead link, which a person is owed a page for and which is no business of the JSON caller;
#: :data:`permissions.RETRYABLE_STATUS` is the RETRYABLE refusal — the identity could not be verified
#: YET — whose page face retries itself. Every one goes through :func:`refusal_response`, which
#: branches on the status.
REFUSED_STATUSES: tuple[int, ...] = (403, 404, permissions.RETRYABLE_STATUS)

_STATE_ATTR = "webui_registrar"
_SECURITY_HEADERS_ATTR = "webui_security_headers"

#: The framing policy for every response that does not carry a CSP of its own.
DEFAULT_CSP = "frame-ancestors 'none'"


class SecurityHeadersMiddleware:
    """ASGI middleware: baseline security headers on every HTTP response.

    Sets ``X-Content-Type-Options: nosniff`` and ``Referrer-Policy: same-origin`` when absent,
    and ``Content-Security-Policy: frame-ancestors 'none'`` only when the response carries no CSP
    at all. A per-site CSP set by ``SiteFrameGuard`` is preserved; ``X-Frame-Options`` is never
    added because it cannot express a per-site origin list.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict) -> None:
            if message.get("type") == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "x-content-type-options" not in headers:
                    headers["X-Content-Type-Options"] = "nosniff"
                if "referrer-policy" not in headers:
                    headers["Referrer-Policy"] = "same-origin"
                if "content-security-policy" not in headers:
                    headers["Content-Security-Policy"] = DEFAULT_CSP
            await send(message)

        await self.app(scope, receive, send_with_headers)


def install_security_headers(app: FastAPI) -> bool:
    """Install :class:`SecurityHeadersMiddleware` on *app* once. Returns whether it was installed."""
    if getattr(getattr(app, "state", None), _SECURITY_HEADERS_ATTR, False):
        return False
    app.add_middleware(SecurityHeadersMiddleware)
    setattr(app.state, _SECURITY_HEADERS_ATTR, True)
    return True


def frontend_enabled(config: dict | None) -> bool:
    """Whether the admin frontend should be installed for *config* (the service's ``webservice``
    block).

    The switch is ``frontend`` and it defaults to ``false``: the frontend is **opt-in while it is
    WIP**, so an existing configuration that does not set ``frontend: true`` gets the REST API only.
    ``false`` — or the key absent — means the shell is never installed (no page routes, no
    ``/auth/*``, no session middleware, no shell assets, no UI background work) and the ``auth:``
    block is not evaluated at all. The gate lives with the shell so the two callers that must agree
    — the app factory and the UI background tasks — read one predicate, never their own copy of the
    rule.
    """
    return bool((config or {}).get("frontend", False))


def create_app() -> FastAPI:
    """Create the WebService application with the access gate already attached.

    The debug documentation endpoints (``/openapi.json``, ``/docs``, ``/redoc``) are added by
    ``WebService.add_debug_routes`` *after* this call: they are created through the app, so they
    inherit the gate, and they keep their own local-networks-only dependency — which the gate
    recognises as a route that guards itself (``permissions.is_self_guarded``).
    """
    return FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(permissions.capability_gate)],
    )


def install_shell(app: FastAPI, node=None, config: dict | None = None) -> Registrar:
    """Install the shell on *app* and return the registrar. Idempotent per app object.

    ``node`` supplies ``config_dir`` to the identity layer (which reads ``bot.yaml`` through it, never
    through a relative path, so a request can never see a different ``bot.yaml`` than the running
    process); ``config`` is the service's own ``webservice.yaml`` block, which carries both the
    session/cookie policy and the auth backends.
    """
    existing = getattr(app.state, _STATE_ATTR, None)
    if existing is not None:
        log.debug("Admin web shell already installed on this application, reusing its registrar.")
        return existing

    # THE SITE CONFIGURATION is parsed and validated BEFORE anything is installed: a block that
    # cannot be served (an unknown tile, a group_role no server names) raises here, so the shell is
    # never installed and the service reports why instead of serving an empty site.
    catalog = sites.install_sites(app, config, config_dir=getattr(node, "config_dir", None))
    # WHERE THE CONSOLE LIVES, decided once: an ENABLED root site owns the site root, so the console
    # moves to its own mount; with no enabled root site (no catalog, or the root site switched off)
    # the console keeps ``/``. Nothing below this line decides it again — the registrar applies the
    # prefix to every page registration and ``mount.url`` builds the addresses pages emit.
    console_prefix = mount.install_console_mount(app, catalog)

    # The capability tables are PROCESS state and this application is not: a stop()/start() or a
    # master/agent switch builds a NEW app in the same process, which re-declares every capability
    # the previous install already declared. With an override still applied that re-declaration is
    # two declarations of one name and ``declare_capability`` refuses it, so the rebuild has to start
    # from the DECLARATIONS — the stored block is applied again below, after every page declared.
    dropped = permissions.reset_to_declared_bases()
    if dropped:
        log.debug("Admin web shell install: restored %d capability(ies) to their declarations before "
                  "the rebuild re-declares them: %s.", len(dropped), ", ".join(sorted(dropped)))

    registrar = Registrar(app, console_prefix=console_prefix)
    # The service's own config, where a PAGE can read it. The log panel's default level lives in
    # webservice.yaml, and a route has no other way to reach it: the constructor argument is not
    # stored anywhere, and reading the YAML again from a request handler would bypass the schema
    # and the service's own loading (tags, defaults, the lazy-write path).
    app.state.webui_config = dict(config or {})
    # The install-wide default language, read once from the bot's own main.yaml (``language:``) and
    # stored on the application: it is the LAST source in the precedence (stored choice ->
    # Accept-Language -> this) and reading it per request would re-open the file on every render.
    app.state.webui_default_language = i18n.default_language(
        getattr(node, "config_dir", None) or "config")
    # The install's config directory, where a CONFIG page reads and writes the bot's own
    # configuration files. Stored once here (like the default language above) so a page never
    # re-derives it from a request — a page that guessed would be able to read a different tree
    # than the running bot. An install with no node (a standalone/tests shell) falls back to the
    # project's own ``config`` directory.
    app.state.webui_config_dir = getattr(node, "config_dir", None) or "config"
    session.install_session_middleware(app, config)
    # ``<path>/`` answers a 308 to ``<path>`` before routing, so a pasted address with a slash
    # behaves like the one without (see ``redirects``). Installed here because the shell is what
    # knows which addresses exist: without a registrar there is nothing to redirect.
    redirects.install_trailing_slash_redirect(app)
    auth.install_auth(app, node, config)
    _install_refusal_handlers(app)
    registrar.register_assets(SHELL_ASSET_PATH, SHELL_STATIC_DIR, permissions.PUBLIC)
    core_router, core_capabilities, core_nav = _core_router()
    registrar.register_pages("shell", core_router, nav=core_nav, capabilities=core_capabilities)
    # THE PUBLIC SITE'S PAGE TREE (see site_pages): one route per configured site page, registered
    # under its own owner with an EMPTY prefix, so the site's addresses are exactly what the site's
    # own prefix builds and the console's mount never moves them. An empty catalog registers nothing
    # and the console keeps ``/``.
    from . import site_pages as site_pages_module
    site_pages_module.register(registrar, catalog)
    # Starlette wraps the most recently added middleware outermost: installing after the site guard
    # and the slash redirect puts the baseline headers around every response they produce, while
    # ``SiteFrameGuard``'s per-site CSP still wins because the middleware never replaces an
    # existing ``Content-Security-Policy``.
    install_security_headers(app)
    # The WRITE surface, under its own owner (see pages/actions.py): registered right after the
    # shell's pages so a path collision is refused loudly here rather than silently winning later.
    from .pages import actions as actions_page
    actions_page.register(registrar)
    # THE APPLY DOOR (see config_apply.py): the ONE control a config save leaves, under its own
    # owner. Registered here, beside the other write surface, so the capability it declares and the
    # two paths it serves exist before any page renders the control that opens it.
    from . import config_apply as apply_module
    apply_module.register(registrar)
    # THE ACTION REGISTRY, also populated here as a belt-and-braces fallback for a shell installed
    # WITHOUT the bot's own plugin load (core/plugin_manager.py::PluginManager._discover_actions):
    # a test stub, or a web process whose plugin list never reached load_plugins. Without it
    # action_available() answers False for everything and every write control is silently omitted.
    _discover_actions(node)
    registrar.environment = templating.build_environment(registrar)

    # A rebuilt application (stop()/start(), a master/agent switch, or a WebService that started
    # after the plugin load) gets a fresh, EMPTY registrar: replay the plugin pages that were
    # recorded when the plugins loaded, or every one of them is silently missing.
    contributors.replay(registrar)
    # THE CONFIGURED ACCESS OVERRIDE, applied ONCE here — after every page has declared (the shell's
    # own above, the plugins' through ``replay``) and before the first request can be answered. It
    # recomputes each effective requirement from its declared base, so a rebuilt application (a
    # takeover, a stop/start) lands on the same matrix instead of stacking a second application.
    # A block this installation cannot honour is refused AS A WHOLE and logged: the declarations stay
    # exactly as shipped rather than half-applied.
    _apply_access_override(app)
    # An ungated surface cannot be seen by the gate or by a route-table test, so say it out loud.
    permissions.audit_mounts(app, context="shell install")

    # set only after every step succeeded: a half-installed shell must not look installed
    setattr(app.state, _STATE_ATTR, registrar)
    app.state.webui_templates = registrar.environment

    summary = registrar.summary()
    log.info("Admin web shell installed: %d route(s), %d capability declaration(s), owner(s) %s, "
             "asset path '%s'.", summary["routes"], summary["capabilities"],
             ", ".join(summary["owners"]) or "-", SHELL_ASSET_PATH)
    return registrar


def _apply_access_override(app: FastAPI) -> None:
    """Apply the configured role → capability override, from ``pages/access``.

    Imported INSIDE the call and never at module import: ``pages.access`` reads this module's pages to
    build its matrix, so a top-level import would be a cycle. The import cannot fail in practice (the
    install above already imported the page), and if it somehow did, the honest answer is the shipped
    declarations — never a half-applied override — so the failure is logged and swallowed.
    """
    try:
        from .pages import access as access_page

        access_page.apply_from_config(app)
    except Exception:
        log.exception("Admin web shell: the access override could not be applied; every capability "
                      "keeps its declared roles.")


def _discover_actions(node=None) -> None:
    """Populate the ACTION REGISTRY for this process — the belt-and-braces call.

    The authoritative population is the bot's own plugin load
    (``core/plugin_manager.py::PluginManager._discover_actions``), which fills the registry for
    every transport — Discord, REST and MCP. THIS call covers a shell installed WITHOUT one: a test
    stub, or a web process whose plugin list never reached ``load_plugins``. Without it the registry
    stays empty, ``action_available`` answers ``False`` for every action, and each control is
    silently omitted — the "looks implemented, never runs" failure this repo has hit before.
    ``tests/test_webui_write_pause.py`` asserts ``action_available("pause_mission")`` through THIS
    shell's own install.

    The plugin list is MCPServer's own (``PluginManager.plugins``, which falls back to the node's
    configured plugin list before ``load_plugins`` has run) — the same source, so the web and MCP
    surfaces cannot disagree about which plugins exist.

    NEVER FATAL: a console that cannot read the plugin list, or a plugin whose ``actions.py``
    explodes on import, must still install and serve its pages — it simply offers no control, and a
    crafted POST gets the seam's typed "not available" refusal. Both failures are logged loudly.
    """
    try:
        from core.actions import discover_actions
    except Exception:
        log.exception("Admin web shell: the action layer could not be imported; no write control "
                      "will be offered on this installation.")
        return
    plugin_names: list[str] = []
    try:
        from core.plugin_manager import PluginManager

        # ``node=None`` (a shell installed without one) has no plugin list to read, and therefore
        # no cluster to act on: the honest answer is the empty list, not a lookup that cannot work.
        if node is not None:
            plugin_names = list(PluginManager(node).plugins)
    except Exception:
        log.exception("Admin web shell: the loaded-plugin list could not be read; no action will "
                      "be discovered and every write control is omitted (a crafted POST is refused "
                      "with a typed answer, never a 500).")
    try:
        registry = discover_actions(plugin_names)
    except Exception:
        log.exception("Admin web shell: action discovery failed for plugin(s) %s.", plugin_names)
        return
    #: the COUNTS are the bot's own INFO line (``core.plugin_manager``); the shell repeats the fact
    #: with the whole name list only when a debugger asks for it, so a start does not print the same
    #: 38-name block twice.
    log.debug("Admin web shell: action registry populated from %d plugin(s) - %d action(s) "
              "available in this process: %s.", len(plugin_names), len(registry),
              ", ".join(sorted(registry)) or "-")


def _core_router() -> tuple[APIRouter, dict[str, str], tuple]:
    """The shell's router, its capability declaration and the console's navigation.

    The shell owns the reserved surface: ``/auth/login`` and ``/auth/logout`` plus the core
    pages here, all registered under the owner name ``shell`` — because the registrar reserves
    ``/auth/*`` and ``/`` (and the ``/static`` asset area) for the shell, a plugin cannot claim a
    login path or the site root, and it cannot bypass the gate either, since it only ever receives
    the registrar.

    The auth paths are absolute constants (:mod:`services.webservice.auth.routes`) and are declared
    ``PUBLIC`` explicitly: with an app-level deny-by-default gate, an undeclared route is refused,
    so the login page must name its capability or nobody could reach the door.

    ONE router for both surfaces, because the registrar's mount does the selecting: the door, the
    language switch, the message map and the theme switch are in
    :data:`services.webservice.mount.FIXED_PATHS` and keep their installation-level addresses,
    while every page here is mounted under the console's prefix. A page module owns its own
    capability, nav item and copy; this function only hands the router over.
    """
    from .pages import access as access_page
    from .pages import audit as audit_page
    from .pages import dashboard as dashboard_page
    from .pages import bans as bans_page
    from .pages import instances as instances_page
    from .pages import live as live_page
    from .pages import logs as logs_page
    from .pages import mods as mods_page
    from .pages import music as music_page
    from .pages import nodes as nodes_page
    from .pages import node_settings as node_settings_page
    from .pages import player_detail as player_detail_page
    from .pages import players as players_page
    from .pages import presets as presets_page
    from .pages import server_detail as server_detail_page
    from .pages import servers as servers_page
    from .pages import settings as settings_page
    from .pages import squadrons as squadrons_page
    from .pages import statistics as statistics_page
    from .pages import users as users_page

    router = APIRouter()
    auth_routes.add_routes(router)
    # the language switch: the shell's own (reserved-adjacent) path, PUBLIC, on the shell's router
    i18n.add_routes(router)
    # the theme switch: likewise PUBLIC (a display cookie, grants nothing), so it works before sign-in
    theme.add_routes(router)
    dashboard_page.add_routes(router)
    logs_page.add_routes(router)
    # the standalone list pages: the FULL inventory behind the dashboard's attention view. One
    # route, one capability and one nav item each, registered flat like the pages above.
    servers_page.add_routes(router)
    # the PER-SERVER page and its Configuration tab: one route, no nav item (reached from a row).
    server_detail_page.add_routes(router)
    nodes_page.add_routes(router)
    # THE STATISTICS PAGE: the strategic, period-based view. One route, one capability and one nav
    # item, Admin-only — the read it renders is installation-wide and carries no scope.
    statistics_page.add_routes(router)
    # THE PER-NODE SETTINGS PAGE: one route, no nav item (reached from a Node row's cogwheel).
    node_settings_page.add_routes(router)
    instances_page.add_routes(router)
    players_page.add_routes(router)
    # THE PER-PLAYER page and its two tabs: three routes, no nav item (reached from a directory row).
    player_detail_page.add_routes(router)
    # THE BANS PAGE: the console's scoped ban list and its LIFT. One route, one capability and one
    # nav item, registered flat like the pages above.
    bans_page.add_routes(router)
    # THE AUDIT PAGE: the cluster's own trail, read-only and Admin-only. One route, one capability
    # and one nav item, in the Cluster group — the table it reads is per cluster.
    audit_page.add_routes(router)
    live_page.add_routes(router)
    # THE SETTINGS PAGE: the schema-driven config page, Admin-only.
    settings_page.add_routes(router)
    # THE PRESETS PAGE: the MizEdit preset files this installation names. One route, one capability
    # and one nav item, registered flat like the pages above.
    presets_page.add_routes(router)
    # THE MODS PAGES: a node's root mods, both owners' dialogs and their action routes. No nav item
    # — the node page is reached from a Nodes row and the other half is a tab on the server page.
    mods_page.add_routes(router)
    # THE MUSIC PAGES: the playlist list and one playlist's editor, with their dialogs and writes.
    # One route each and one nav item, registered flat like the pages above.
    music_page.add_routes(router)
    # THE SQUADRONS PAGE: the squadron list and its three writes. One route for the page and one
    # for each write, registered flat like the pages above.
    squadrons_page.add_routes(router)
    # THE ACCESS PAGE: the role → capability matrix. Registered LAST among the pages that join the
    # sidebar, and it must be, because the page it renders is every OTHER page's capability — it
    # reads the declaration, so it can only be whole once everything else has declared.
    # THE USER MANAGEMENT PAGE: the local accounts and the Discord sign-in. Registered before Access
    # (which renders its capabilities), beside Audit in the Administration group.
    users_page.add_routes(router)
    access_page.add_routes(router)
    capabilities = dict(auth_routes.capabilities())
    capabilities.update(i18n.capabilities())
    capabilities.update(theme.capabilities())
    capabilities.update(dashboard_page.capabilities())
    capabilities.update(logs_page.capabilities())
    capabilities.update(servers_page.capabilities())
    capabilities.update(server_detail_page.capabilities())
    capabilities.update(nodes_page.capabilities())
    capabilities.update(statistics_page.capabilities())
    capabilities.update(node_settings_page.capabilities())
    capabilities.update(instances_page.capabilities())
    capabilities.update(players_page.capabilities())
    capabilities.update(player_detail_page.capabilities())
    capabilities.update(bans_page.capabilities())
    capabilities.update(audit_page.capabilities())
    capabilities.update(live_page.capabilities())
    capabilities.update(settings_page.capabilities())
    capabilities.update(presets_page.capabilities())
    capabilities.update(mods_page.capabilities())
    capabilities.update(music_page.capabilities())
    capabilities.update(squadrons_page.capabilities())
    capabilities.update(users_page.capabilities())
    capabilities.update(access_page.capabilities())
    # EACH ENTRY DECLARES ITS OWN GROUP AND GLYPH on its own nav item; the shell only says which pages
    # join the sidebar, never which heading a page belongs under (``registry.NAV_GROUPS`` fixes the
    # headings and their order, and a class of wrong grouping is refused when the item is built). The
    # order below is the order the rail DRAWS: the ungrouped entries first (above every heading, in
    # this order), then one run per heading — Nodes before Servers, Squadrons before Bans, Presets
    # before Music, Access before User management before Audit. Logs
    # and Instances are still PAGES — their routes are registered above and stay reachable/linkable —
    # but they contribute NO nav entry: their content is already on the Dashboard (the
    # Servers/Nodes/Instances tabs and the log panel with its expanded mode). The Players page IS an
    # entry: it is the database's player directory, not the Dashboard's live roster tab. A page whose
    # module declares no nav item is simply not a menu entry; it is reached the way the Dashboard
    # presents it. See pages/instances.py and pages/logs.py.
    return router, capabilities, (dashboard_page.nav_items()
                                  + statistics_page.nav_items()
                                  + nodes_page.nav_items()
                                  + servers_page.nav_items()
                                  + players_page.nav_items()
                                  + squadrons_page.nav_items()
                                  + bans_page.nav_items()
                                  + settings_page.nav_items()
                                  + presets_page.nav_items()
                                  + music_page.nav_items()
                                  + access_page.nav_items()
                                  + users_page.nav_items()
                                  + audit_page.nav_items())


# ---------------------------------------------------------------------------------------------
# the refusal, rendered for the caller that can read it
# ---------------------------------------------------------------------------------------------
#
# One factory, registered by status (see REFUSED_STATUSES). The decision of WHICH face a caller gets
# is ``permissions.wants_error_page`` — never re-derived here, so the two cannot drift.

def _install_refusal_handlers(app: FastAPI) -> None:
    """Register the one handler that gives a refusal its two faces, by STATUS.

    By status and not by exception class: an ``HTTPException`` is what every route raises, and a
    class-level handler would have to re-implement FastAPI's own JSON for the callers that must keep
    it (a body identical to the one they read before this change is the wire contract).
    """
    for status in REFUSED_STATUSES:
        app.add_exception_handler(status, _refusal_handler(status))


def install_refusal_handlers(app: FastAPI) -> None:
    """Public entry point for :func:`_install_refusal_handlers`.

    The one caller outside this module is the setup console
    (:func:`services.webservice.setup.app.create_setup_app`), which serves its own application and
    must answer a refusal — a missing CSRF token on a tour write, say — the same way the admin shell
    does instead of depending on whatever handler FastAPI's default happens to be. With no identity
    layer installed, ``refusal_response`` renders the standalone page rather than bouncing the
    caller to a login door this application does not serve.
    """
    _install_refusal_handlers(app)


def _refusal_handler(status_code: int):
    async def handler(request, exc):
        return refusal_response(request, exc, status_code=status_code)
    return handler


def refusal_response(request, exc, *, status_code: int | None = None):
    """The answer to a refusal: a login door, an HTML page, or the JSON it has always been.

    * a non-browser caller (no ``text/html``, or an API path) gets ``{\"detail\": ...}`` — the same
      body, status and ``Retry-After`` header FastAPI's default handler produced, untouched;
    * a browser on a page path facing the RETRYABLE refusal (``RETRYABLE_STATUS``: the identity
      could not be verified *yet*) gets :func:`retryable_page` — a page that retries itself. It is
      NEVER sent to the login door: the session is intact, only the verification is late;
    * an anonymous browser on a page path gets a redirect to the login door, carrying the path so
      the visitor lands where they were going (never the query string — it is attacker-controlled);
    * a signed-in browser gets a page carrying the REAL status code.

    Nothing from the request reaches the 403 page: no path, no query, no ``detail`` (the handler is
    reachable from every route, so copy naming one of them is wrong on the next). The retryable page
    is the one exception, and it takes no request data either: it re-requests
    ``location.pathname`` in the browser, never a server-interpolated path.
    """
    status = status_code or getattr(exc, "status_code", 403)
    if not permissions.wants_error_page(request):
        return JSONResponse({"detail": getattr(exc, "detail", None)}, status_code=status,
                            headers=getattr(exc, "headers", None))
    # the standalone pages are composed in Python, so their copy is translated AT RENDER through the
    # request's own per-language environment (see :func:`_page_language_and_translator`).
    language, translate = _page_language_and_translator(request)
    if status == 404:
        # A MISSING ADDRESS IS NOT A REFUSAL. Nothing was denied and nothing was written, so the page
        # carries no "was my work saved?" question and — the rule this branch exists for — the visitor
        # is NEVER sent to a login door for it: a dead link on a public site would otherwise bounce an
        # anonymous reader to a login page that has nothing to do with what they asked for.
        # ``console_prefix`` answers "is a public site served at /": the console only moves under a
        # prefix of its own while one is, so a non-empty prefix is that fact stated by the mount.
        return HTMLResponse(refusal_page(status, language=language, translate=translate,
                                         site_at_root=bool(mount.console_prefix(
                                             getattr(request, "app", None)))),
                            status_code=status)
    if status == permissions.RETRYABLE_STATUS:
        # The visitor could not be verified *right now* — the bot has just started and is
        # rebuilding its member view. The generic refusal page would wrongly say "access denied"
        # and the anonymous path would bounce them to the login door the message says is not
        # needed, so this is its own face: "you are still signed in, this will retry".
        retry_after = _retry_after_seconds(exc)
        return HTMLResponse(retryable_page(status, retry_after=retry_after, language=language,
                                           translate=translate),
                            status_code=status,
                            headers={"Retry-After": str(retry_after)})
    # a 403 is raised by the gate or by a dependency, both of which run BEFORE the handler — so a
    # refused write really did save nothing, and saying so is the one thing its author needs to read
    wrote = request.method not in ("GET", "HEAD", "OPTIONS")
    if _is_signed_in(request):
        return HTMLResponse(refusal_page(status, wrote=wrote, language=language, translate=translate),
                            status_code=status)
    redirect = _login_redirect(request)
    if redirect is None:
        # no identity layer is installed, so there is no login door to send anyone to: a page is
        # the only honest answer (a redirect would land on a 404)
        return HTMLResponse(refusal_page(status, wrote=wrote, language=language, translate=translate),
                            status_code=status)
    return redirect


def _page_language_and_translator(request) -> tuple[str, "object"]:
    """The standalone refusal pages' ``(language, translator)`` for THIS request.

    ``refusal_page`` / ``retryable_page`` are whole documents composed in Python (no template, so no
    Jinja render step) — but their copy is still the reader's, so it is translated AT RENDER, through
    the request's own per-language environment, exactly as a template is: the environment's installed
    translations object (``i18n.environment_for``), never a module-level ``set_language``. The
    ``i18n._`` marker is only an extraction marker and stays the safe fallback (an identity, i.e.
    English) so composing an error page can never itself raise — not even when the shell's templates
    are not installed.
    """
    try:
        environment = i18n.environment_for(request)
        # the environment's own translations object: its ``gettext`` global IS the raw
        # ``translations.gettext`` (Jinja's ``_`` is a context-bound alias, useless outside a render)
        translate = environment.globals.get("gettext") or i18n._
    except Exception:  # noqa: BLE001 - an error page must render even if i18n is unavailable
        log.debug("Web UI refusal: no per-language environment; the page copy stays English.")
        translate = i18n._
    try:
        language = i18n.resolve_language(request)
    except Exception:  # noqa: BLE001 - the language is cosmetic; never fail the error path for it
        language = i18n.BASE_LANGUAGE
    return language, translate


def _is_signed_in(request) -> bool:
    """Whether this request carries a resolvable identity. A failing identity layer means NOT signed
    in — the safe direction, because the visitor is then sent to the login door."""
    manager = getattr(getattr(request.app, "state", None), "webui_auth", None)
    if manager is None:
        return False
    try:
        return manager.authenticate(request) is not None
    except Exception:
        log.exception("Web UI refusal: the identity layer failed while answering a refusal; "
                      "treating the caller as anonymous")
        return False


def _login_redirect(request):
    """A redirect to the door, or ``None`` when no identity layer is installed.

    WHICH door — the login page, or straight into the Discord sign-in flow when Discord is the only
    one enabled — is decided by the auth layer (:func:`services.webservice.auth.routes.
    login_redirect`), which owns the doors value the login page itself renders from. One owner, so
    the page and the bounce cannot disagree; and the bounce goes through the existing start route,
    never a hand-built authorize URL.
    """
    return auth_routes.login_redirect(request)


#: the refusal page's look. Namespaced under ``.refusal`` and kept HERE rather than in the surface
#: sheet: it is a standalone document with no shell chrome (an error page loaded while the shell
#: itself is unavailable must not depend on the shell), and a class this narrow has no business
#: among the shell's layout rules.
_REFUSAL_STYLE = """<style>
.refusal { max-width: 40rem; margin: 12vh auto; padding: 0 1.5rem;
  font: 16px/1.5 system-ui, sans-serif; }
.refusal h1 { font-size: 1.25rem; margin: 0 0 .5rem; }
.refusal p { margin: 0 0 1rem; }
.refusal .refusal-status { opacity: .7; font-variant-numeric: tabular-nums; }
</style>"""


def refusal_page(status_code: int, *, wrote: bool = False,
                 language: str = i18n.BASE_LANGUAGE, translate=None,
                 site_at_root: bool = False) -> str:
    """The HTML a browser is refused with. Takes no request data — see :func:`refusal_response`.

    ``wrote`` swaps the sentence a person reads after SUBMITTING something: "was my work saved?" is
    the only question they have, and a refusal raised before the handler means the answer is no.

    The copy is chosen by STATUS: a 404 says the address is not there and asks no question about the
    visitor's access, every other status keeps the access refusal.

    ``site_at_root`` — a public site is served at ``/`` — changes only a 404's way out: the offer is
    the site, at ``/``. Every other case offers the console's own start page.

    The copy is composed in Python, so it is translated AT RENDER: ``translate`` is the request's own
    ``_`` (the per-language environment's, see :func:`_page_language_and_translator`) and ``language``
    is its code, carried into the ``lang`` attribute. Both default to the source language (English),
    so the standalone document is byte-for-byte what it was when no request context exists.
    """
    _ = translate or i18n._
    if status_code == 404:
        heading = _("Page not found")
        title = heading
        message = _("This address does not exist. Check the link, or use the menu to find what you "
                    "were looking for.")
        # THE WAY OUT IS THE SITE ROOT, NEVER THE CONSOLE'S OWN MOUNT. While a public site is served
        # at ``/`` the console lives under a prefix of its own, and a reader who followed a dead link
        # has no business being sent into the admin console: the offer is the public site. With no
        # site at the root, ``/`` IS the console's start page, so one address answers both cases.
        if site_at_root:
            site_label = _("Open the public site")
            way_out = f'<p><a href="/">{site_label}</a></p>'
        else:
            back_label = _("Return to the dashboard")
            way_out = f'<p><a href="{mount.url("/")}">{back_label}</a></p>'
    else:
        heading = _("Access denied")
        title = _("access denied")
        message = (_("Your request could not be completed, and nothing was saved.")
                   if wrote else
                   _("Your account does not have access to this page."))
        back_label = _("Return to the dashboard")
        way_out = f'<p><a href="{mount.url("/")}">{back_label}</a></p>'
    return (
        "<!doctype html>\n"
        f'<html lang="{language}">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{status_code} - {title}</title>\n"
        f'<link rel="stylesheet" href="{SHELL_ASSET_PATH}/shell.css">\n'
        f"{_REFUSAL_STYLE}\n"
        '</head>\n<body>\n<main class="refusal">\n'
        f"<h1>{heading}</h1>\n"
        f"<p>{message}</p>\n"
        f'<p class="refusal-status">HTTP {status_code}</p>\n'
        f"{way_out}\n"
        "</main>\n</body>\n</html>\n"
    )


# ---------------------------------------------------------------------------------------------
# the RETRYABLE refusal's page face: signed in, not yet verifiable, and it retries itself
# ---------------------------------------------------------------------------------------------
#
# The gate answers an identity it cannot verify *yet* with ``RETRYABLE_STATUS`` + ``Retry-After``
# (``permissions.mark_identity_unverifiable``). Every non-browser caller keeps the JSON body it has
# always had; a browser needs a page that says what is actually happening — the bot has just
# started and is verifying identities — and re-requests the path on its own, so a restart becomes a
# short pause instead of a manual reload.

#: How long the page keeps retrying before it stops and offers a manual retry (seconds). Bounded on
#: purpose: an auto-retrying page that never gives up and never explains itself is the failure mode
#: this bound exists to avoid.
RETRYABLE_PAGE_BUDGET_S = 60
#: The most automatic re-requests the page makes, however small ``Retry-After`` is — the second,
#: independent bound, so a tiny ``Retry-After`` cannot spin the page hundreds of times.
RETRYABLE_PAGE_MAX_ATTEMPTS = 10


def _retry_after_seconds(exc, *, default: int = 5) -> int:
    """The ``Retry-After`` the refusal carries, as a positive int of seconds.

    The gate always sets it; a missing or malformed header falls back to *default* rather than
    dropping the pause to zero (which would hammer) or raising on the error path.
    """
    headers = getattr(exc, "headers", None) or {}
    try:
        value = int(str(headers.get("Retry-After")))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def retryable_page(status_code: int, *, retry_after: int,
                   language: str = i18n.BASE_LANGUAGE, translate=None) -> str:
    """The HTML a browser gets while its identity cannot be verified YET.

    A standalone document like :func:`refusal_page` — an error page must not depend on the shell —
    carrying its own retry: it re-requests EXACTLY what the visitor asked for — the path AND its query
    string (``location.pathname + location.search`` in the browser, never server-interpolated request
    data) after *retry_after* seconds, bounded by
    :data:`RETRYABLE_PAGE_MAX_ATTEMPTS` and :data:`RETRYABLE_PAGE_BUDGET_S`, then stops and offers a
    manual retry. It is NEVER a redirect to the login door: the visitor is signed in and the session
    is intact; only the verification is late. No data is served, here or on the retry — fail closed
    is unchanged.

    Like :func:`refusal_page`, the copy is composed in Python and translated AT RENDER through
    ``translate`` (the request's own ``_``) with ``language`` for the ``lang`` attribute; both default
    to the source language, so a caller with no request context gets the English document unchanged.
    The two JS status lines are the page's own copy too, so they are translated as well — emitted
    through :func:`json.dumps` so a translation can never break the script literal.
    """
    _ = translate or i18n._
    retry_ms = retry_after * 1000
    budget_ms = RETRYABLE_PAGE_BUDGET_S * 1000
    still_signed_in = _("You are still signed in &mdash; no new sign-in is needed. The console has "
                        "just started and is verifying your identity; this page will retry by itself.")
    stopped = json.dumps(_("Still not ready. Retry by hand when you are ready."), ensure_ascii=False)
    changed = json.dumps(_("The answer changed. Reload to continue."), ensure_ascii=False)
    # the page's own copy, hoisted out of the f-strings: a ``_()`` call inside one is not reachable by
    # every extraction tool, so a string left there never reaches the catalogs
    title_text = _("verifying your identity")
    heading_text = _("The console is starting up")
    status_text = _("Retrying automatically&hellip;")
    retry_text = _("Retry now")
    return (
        "<!doctype html>\n"
        f'<html lang="{language}">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{status_code} - {title_text}</title>\n"
        f'<link rel="stylesheet" href="{SHELL_ASSET_PATH}/shell.css">\n'
        f"{_REFUSAL_STYLE}\n"
        '</head>\n<body>\n<main class="refusal">\n'
        f"<h1>{heading_text}</h1>\n"
        f"<p>{still_signed_in}</p>\n"
        f'<p class="refusal-status" id="retryable-status">{status_text}</p>\n'
        f'<p><a id="retryable-retry" href="" hidden>{retry_text}</a></p>\n'
        "</main>\n"
        "<script>\n"
        "(function () {\n"
        f"  var RETRY_MS = {retry_ms};\n"
        f"  var BUDGET_MS = {budget_ms};\n"
        f"  var MAX_ATTEMPTS = {RETRYABLE_PAGE_MAX_ATTEMPTS};\n"
        "  var path = window.location.pathname + window.location.search;\n"
        "  var statusEl = document.getElementById(\"retryable-status\");\n"
        "  var retryLink = document.getElementById(\"retryable-retry\");\n"
        "  var attempts = 0;\n"
        "  var startedAt = Date.now();\n"
        "  var done = false;\n"
        "  var timer = null;\n"
        "  function setStatus(text) { if (statusEl) { statusEl.textContent = text; } }\n"
        "  function stop(text) {\n"
        "    done = true;\n"
        "    if (timer) { clearInterval(timer); timer = null; }\n"
        "    setStatus(text);\n"
        "    if (retryLink) { retryLink.removeAttribute(\"hidden\"); }\n"
        "  }\n"
        "  function attempt() {\n"
        "    if (done) { return; }\n"
        "    attempts += 1;\n"
        "    if (attempts > MAX_ATTEMPTS || Date.now() - startedAt > BUDGET_MS) {\n"
        f"      stop({stopped});\n"
        "      return;\n"
        "    }\n"
        "    fetch(path, { headers: { \"accept\": \"text/html\" }, credentials: \"same-origin\" })\n"
        "      .then(function (response) {\n"
        "        if (response.ok) { window.location.reload(); return; }\n"
        "        if (response.status === 503) {\n"
        "          var asked = parseInt(response.headers.get(\"retry-after\"), 10);\n"
        "          if (!isNaN(asked) && asked > 0 && asked * 1000 > RETRY_MS) {\n"
        "            RETRY_MS = asked * 1000;\n"
        "          }\n"
        "          return;\n"
        "        }\n"
        f"        stop({changed});\n"
        "      })\n"
        "      .catch(function () { /* a network hiccup: the timer tries again */ });\n"
        "  }\n"
        "  if (retryLink) { retryLink.setAttribute(\"href\", path); }\n"
        "  timer = setInterval(attempt, RETRY_MS);\n"
        "})();\n"
        "</script>\n</body>\n</html>\n"
    )

