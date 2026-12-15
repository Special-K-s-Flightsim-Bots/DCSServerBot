import asyncio
import ipaddress
import logging
import os
import time
import uvicorn

from collections.abc import Mapping
from contextlib import contextmanager, suppress
from core import Service, ServiceRegistry, NodeImpl, DEFAULT_TAG, Port, PortType
from fastapi import FastAPI, HTTPException, Depends
from fastapi.openapi.docs import get_swagger_ui_html, get_redoc_html
from fastapi.openapi.utils import get_openapi
from services.servicebus import ServiceBus
from services.radar.service import RadarService
from services.webservice import db_pool
from services.webservice.auth.discord_oauth import secure_client_secret
from services.webservice.shell import create_app, frontend_enabled, install_shell
from services.webservice.site_pages import printable
from starlette.requests import Request
from typing_extensions import override
from uvicorn import Config

from core.utils.yaml_helper import new_yaml

#: The listener and port the service uses when the config states neither, and the values a config
#: auto-created for the REST API plugin is written with.
DEFAULT_LISTEN = '0.0.0.0'
DEFAULT_PORT = 9876

#: The headers, in precedence order, naming the client a request CLAIMS to come from. Both are
#: caller-controlled: they are a LABEL for the debug access line, and ``api_auth`` uses their
#: PRESENCE (never the value) to refuse the ``local`` scope — a loopback peer carrying one is
#: classified from the forwarded address instead.
CLAIMED_CLIENT_HEADERS: tuple[str, ...] = ("cf-connecting-ip", "x-forwarded-for")

#: The debug access line's marker for the address it prints (see :func:`proxy_marker`).
PROXIED, DIRECT = "[proxied]", "[direct]"

#: The REST API plugin's config file, relative to the node's config dir.
RESTAPI_PLUGIN_CONFIG = os.path.join('plugins', 'restapi.yaml')


def _is_loopback_listen(listen) -> bool:
    """Whether a bind address is loopback-only (only local callers and a same-host proxy reach it)."""
    text = str(listen or '').strip()
    if text.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def _restapi_local_level(config_dir: str) -> str | None:
    """The resolved ``security.default.local`` of the REST API plugin, or None when not installed."""
    path = os.path.join(config_dir, RESTAPI_PLUGIN_CONFIG)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding='utf-8') as infile:
            data = new_yaml().load(infile)
    except Exception:
        return None
    block = data.get(DEFAULT_TAG) if isinstance(data, Mapping) else None
    security = block.get('security') if isinstance(block, Mapping) else None
    default = security.get('default') if isinstance(security, Mapping) else None
    if not isinstance(default, Mapping):
        return 'none' if 'default' not in (security or {}) else 'jwt'
    return default.get('local', 'jwt')


def claimed_client(request: Request) -> str:
    """The client the request NAMES: ``CF-Connecting-IP``, else the head of ``X-Forwarded-For``.

    ``-`` when neither header carries a value. The answer is sanitised like every other printed
    header, and it is a LABEL for the access line — never an address anything trusts.
    """
    for header in CLAIMED_CLIENT_HEADERS:
        value = request.headers.get(header)
        if not value:
            continue
        claimed = printable(value.split(",")[0])
        if claimed:
            return claimed
    return "-"


def reported_client(request: Request) -> str:
    """The address the server reports for this request: ``request.client.host``.

    That is the socket peer only when no proxy rewrote it. uvicorn's ``ProxyHeadersMiddleware``
    (``proxy_headers`` is on by default) REPLACES ``scope["client"]`` with the forwarded address
    when the connection arrives from a trusted proxy, so behind one this is the VISITOR, not the
    hop, and no code here can tell the two apart — :func:`proxy_marker` says which it is.
    """
    client = getattr(request, "client", None)
    if client is None:
        return "-"
    return printable(getattr(client, "host", "") or "") or "-"


def proxy_marker(request: Request) -> str:
    """``[proxied]`` when the printed address is a forwarded one, ``[direct]`` otherwise.

    Proxied when the request carries a forwarding header, or — the shape a trusted proxy's rewrite
    leaves behind — when the reported client equals the value the request claims.
    """
    claimed = claimed_client(request)
    reported = reported_client(request)
    if claimed != "-" or (reported != "-" and reported == claimed):
        return PROXIED
    return DIRECT


def request_agent(request: Request) -> str:
    """The User-Agent as one printable line; a double quote becomes ``'`` so it cannot end the field."""
    return printable(request.headers.get("user-agent") or "-").replace('"', "'")


def request_target(request: Request) -> str:
    """The request's path only, as one sanitised field; any query string is discarded.

    The path is DECODED percent-encoding, so ``%0A`` would arrive as a real newline: printing it
    through :func:`printable` is what keeps one request on one log line.
    """
    path = request.scope.get("path") or request.url.path
    return printable(path)


class SignalFreeServer(uvicorn.Server):
    """A uvicorn server that serves without touching the process signal handlers.

    The bot owns Ctrl+C: the interrupt has to reach ``asyncio_run`` as a ``KeyboardInterrupt``, so
    this server installs no SIGINT/SIGTERM handler of its own and stops only through
    :meth:`WebService.stop`, which sets ``should_exit``/``force_exit`` and closes the open streams.
    """

    @contextmanager
    def capture_signals(self):
        """A null ``capture_signals``: no handler is registered and none is restored.

        uvicorn's ``serve()`` wraps ``_serve()`` in this context manager; overriding it to yield
        leaves the process handlers alone. If a future uvicorn stops calling it, nothing replaces
        the default ``KeyboardInterrupt`` handler anyway, so the override is merely inert.
        """
        yield


class DropCancellationRecords(logging.Filter):
    """Drop a log record whose exception IS a cancellation.

    A cancelled request carries no failure to act on and nothing to fix, and a forced server exit
    (see :meth:`WebService.stop`) cancels every request in flight, so an open event stream ends in a
    ``CancelledError`` raised inside ``receive()``. uvicorn logs any exception escaping an ASGI app
    as ``Exception in ASGI application``; this keeps that shape out of the log without touching a
    record that reports a real error. The filter sits on the logger, so it also stops the record
    reaching the handlers the bot attached to the root logger.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, asyncio.CancelledError)


def drop_cancellation_records(logger: logging.Logger | None = None) -> None:
    """Install :class:`DropCancellationRecords` on uvicorn's error logger, once per process.

    ``logger`` is for the tests; the service passes nothing and gets ``uvicorn.error``, the logger
    every ASGI-app failure is reported through.
    """
    logger = logger if logger is not None else logging.getLogger("uvicorn.error")
    if not any(isinstance(f, DropCancellationRecords) for f in logger.filters):
        logger.addFilter(DropCancellationRecords())


@ServiceRegistry.register(master_only=True, depends_on=[ServiceBus, RadarService])
class WebService(Service):

    def _secure_client_secret(self) -> bool:
        """Move ``auth.discord.client_secret`` into the secret store; True when it was moved.

        Returns whether the config changed, and the caller writes the file. ``frontend: false``
        does not exempt it: that switch skips the LOGIN, not the secret sitting in plain text.
        """
        block = self.locals.get(DEFAULT_TAG) or {}
        auth = block.get('auth') if isinstance(block, dict) else None
        discord = auth.get('discord') if isinstance(auth, dict) else None
        if not secure_client_secret(discord, config_dir=self.node.config_dir):
            return False
        self.log.info(f"  - {self.name}: Discord client secret found, removing it from yaml ...")
        return True

    def __init__(self, node: NodeImpl):
        super().__init__(node)
        # installed before the server exists, and unconditionally: a config auto-created later, or an
        # app rebuilt after a master/agent switch, is then still covered
        drop_cancellation_records()
        if self._secure_client_secret():
            self.save_config()
        cfg = self.get_config()
        if not cfg:
            legacy_config = os.path.join(self.node.config_dir, 'plugins', 'restapi.yaml')
            if os.path.exists(legacy_config):
                self.install()
                self.locals = self.read_locals()
                cfg = self.get_config()

        self.task = None
        self.server = None
        self.ui = None
        #: the upgrade poll's task — created in ``start()``, cancelled in ``stop()``
        self.upgrade_task = None
        #: the DCS update poll's task — created in ``start()``, cancelled in ``stop()``
        self.dcs_task = None
        #: the post-update checks the node's hook schedules, kept referenced until they finish
        self.dcs_tasks: set[asyncio.Task] = set()
        #: the render warm-up's task — created in ``start()``, cancelled in ``stop()``
        self.warm_task = None
        #: the ready-time scope audit's task — created in ``start()``, cancelled in ``stop()``
        self.scope_task = None
        if cfg:
            self._warn_local_none_behind_loopback(cfg)
            self.app = self._create_app()
            self.config = Config(
                app=self.app,
                host=cfg.get('listen', DEFAULT_LISTEN),
                port=cfg.get('port', DEFAULT_PORT),
                workers=1,
                log_level=logging.WARNING,
                log_config=None,
                use_colors=False,
                lifespan="off"
            )
            self.config.extra_kwargs = {"backlog": 2048}
            self.server = SignalFreeServer(config=self.config)
        else:
            self.app = None

    def _warn_local_none_behind_loopback(self, cfg: dict) -> None:
        """Warn when loopback callers are unauthenticated while a same-host proxy may relay them.

        A loopback bind is the one deployment where a reverse proxy on the same host is the only
        way external traffic arrives; if the REST API treats loopback as ``none``, a proxy that
        omits the forwarding header would hand every external caller that scope.
        """
        listen = cfg.get('listen', DEFAULT_LISTEN)
        if not _is_loopback_listen(listen):
            return
        if _restapi_local_level(self.node.config_dir) != 'none':
            return
        self.log.warning(
            f"{self.name}: REST API `security.default.local` resolves to 'none' while the web "
            f"service listens on loopback ({listen}). A same-host reverse proxy reaches it "
            f"through loopback: set `local: api_key` (or `jwt`), or make the proxy send "
            f"X-Forwarded-For.")

    def install(self):
        """Create the service config a REST API installation needs, and nothing else.

        The file carries the two keys that start the HTTP server, at the values the service itself
        falls back to. A REST API's own settings — ``auth``, ``security``, ``endpoints``,
        ``prefix`` — are NOT part of this file: they belong to ``plugins/restapi.yaml``, which is
        the file the plugin reads, and this schema refuses them.
        """
        new_config = os.path.join(self.node.config_dir, 'services', 'webservice.yaml')
        if os.path.exists(new_config):
            return
        os.makedirs(os.path.dirname(new_config), exist_ok=True)
        with open(new_config, mode='w', encoding='utf-8') as new_out:
            new_yaml().dump({DEFAULT_TAG: {'listen': DEFAULT_LISTEN, 'port': DEFAULT_PORT}}, new_out)

    def _create_app(self) -> FastAPI:
        """Create the FastAPI app and install the admin web shell on it.

        Called from both app-creation paths: __init__ (config exists) and start() (after stop()
        dropped the app, e.g. across a master/agent switch). The shell install is idempotent, the
        app object is not — anything registered in __init__ only would be gone after a takeover.
        """
        app = create_app()
        # debug endpoints first: they are created through the app, so they carry the access gate,
        # and they keep their own local-networks-only dependency (which the gate recognises as a
        # route that guards itself)
        if self.get_config().get('debug', False):
            self.add_debug_routes(app)
        if frontend_enabled(self.get_config()):
            self.ui = install_shell(app, self.node, self.get_config())
        else:
            # ``frontend: false`` — install NO shell at all: no page route, no ``/auth/*``, no
            # session middleware, no shell assets and no UI background work. The ``auth:`` block is
            # not evaluated (the whole install is skipped), so a stale login block cannot hold an
            # API-only operator hostage, and the REST API is untouched. The refusal handlers, the
            # access gate and the debug endpoints come from ``create_app`` and stay as they are.
            self.ui = None
            self.log.info(f"{self.name}: The admin frontend is disabled (frontend: false); the "
                          f"auth block was skipped and this service runs as a REST API only.")
        return app

    def add_debug_routes(self, app: FastAPI):
        self.log.warning("WebService: Debug is enabled, you might expose your API functions!")

        # ONE access line per request, on THIS service's logger. Not uvicorn's: the Config above sets
        # ``log_config=None``, and uvicorn then empties ``uvicorn.access``' handlers and turns its
        # propagation off, so a level on that logger prints nothing at all.
        #
        # The middleware is registered only under ``debug``, sits OUTSIDE the access gate (a refused
        # request is exactly what the line has to show), reads no body and touches no file. Its
        # logging can never raise into the response: a failure is reported at DEBUG and swallowed.
        @app.middleware("http")
        async def log_request(request: Request, call_next):
            started = time.perf_counter()
            response = await call_next(request)
            try:
                elapsed = round((time.perf_counter() - started) * 1000)
                self.log.info(f"WebService: {reported_client(request)} "
                              f"{proxy_marker(request)} "
                              f"\"{request.method} {request_target(request)}\" -> "
                              f"{response.status_code} {elapsed}ms ua=\"{request_agent(request)}\"")
            except Exception:
                self.log.debug(f"WebService: the debug access line could not be written for "
                               f"{request.method} {request.scope.get('path', '')}", exc_info=True)
            return response

        def local_networks_only(request: Request):
            if not request.client:
                raise HTTPException(status_code=404, detail="Not found.")

            try:
                client_ip = ipaddress.ip_address(request.client.host)
            except ValueError:
                raise HTTPException(status_code=404, detail="Not found.")

            if not client_ip.is_loopback and not client_ip.is_private:
                raise HTTPException(status_code=404, detail="Not found.")

        # Enable OpenAPI schema
        app.add_api_route(
            "/openapi.json",
            lambda: get_openapi(
                title="DCSServerBot REST API",
                version=f"{self.node.bot_version}.{self.node.sub_version}",
                description="REST functions to be used for DCSServerBot.",
                routes=app.routes,
            ),
            include_in_schema=False,
            dependencies=[Depends(local_networks_only)]
        )

        # Enable Swagger UI
        app.add_api_route(
            "/docs",
            lambda: get_swagger_ui_html(
                openapi_url="/openapi.json",
                title="DCSServerBot REST API - Swagger UI",
            ),
            include_in_schema=False,
            dependencies=[Depends(local_networks_only)]
        )

        # Enable ReDoc
        app.add_api_route(
            "/redoc",
            lambda: get_redoc_html(
                openapi_url="/openapi.json",
                title="DCSServerBot REST API - ReDoc",
            ),
            include_in_schema=False,
            dependencies=[Depends(local_networks_only)]
        )

    @override
    async def start(self):
        if not self.server:
            return

        await super().start()

        if not self.app:
            self.app = self._create_app()
            self.config.app = self.app

        # THE WEB POOL, before a single page can be served: every site and console read draws from
        # this one, so it exists before the listener does. Idempotent, so a restart after a
        # master/agent switch reuses the pool it already has.
        await db_pool.start(self.node, self.get_config())

        # run server in the background but guard against SystemExit
        async def run_server():
            for i in range(5):
                try:
                    await self.server.serve()
                    break
                except (SystemExit, OSError) as ex:
                    if ((isinstance(ex, OSError) and ex.errno in [10013, 10048]) or
                            (isinstance(ex, SystemExit) and ex.code == 1)):
                        if i < 4:
                            await asyncio.sleep(1)
                            continue
                        self.log.error(f"{self.name}: Could not bind to port {self.config.port} after {i} retries.")
                    else:
                        self.log.exception(f"{self.name}: Uvicorn crashed: {ex}")
                    break
                except asyncio.CancelledError:
                    break
                except Exception as ex:
                    self.log.exception(f"{self.name}: Uvicorn crashed: {ex}")
                    break

        self.task = asyncio.create_task(run_server())
        # THE UPGRADE POLL: a background check of every node the console knows, from the
        # node's OWN API (``Node.upgrade_pending()``) — never from a page render. The four triggers
        # live in ``services/webservice/upgrade.py`` (start = the poller's first, full sweep);
        # "immediately after an Upgrade is accepted" is the node route's own call to
        # ``upgrade.check_node``, and a node coming online is a newcomer the sampler notices.
        #
        # It is UI BACKGROUND WORK, so with the frontend off it must not run at all: no node is
        # ever polled for a console nobody serves (``frontend_enabled`` is the one rule the app
        # factory reads too).
        if frontend_enabled(self.get_config()):
            self.upgrade_task = asyncio.create_task(self._poll_upgrades())
            # THE DCS UPDATE POLL: the sibling of the upgrade poll, for each node's DCS
            # installation (branch, version, newer build on that branch) — the node's OWN API,
            # never a page render. The four triggers live in ``services/webservice/dcs_update.py``
            # (start = the poller's first, full sweep); a node coming online is a newcomer the
            # sampler notices, and a re-check after an accepted update is that module's
            # ``check_node``.
            self.dcs_task = asyncio.create_task(self._poll_dcs_updates())
            # THE UPDATE'S OWN DOOR: a DCS update that runs in THIS process tells us nothing by any
            # cached state — the node's files change under a cache the console filled before it
            # started. The node fires its ``after_dcs_update`` hook when the updater returns, and this
            # registers the console on it, so the pre-update answer is replaced at once instead of
            # waiting for the amber beat or the six-hour sweep. Registered only with the frontend on:
            # there is no console to refresh otherwise.
            self.node.register_callback('after_dcs_update', self.name, self.after_dcs_update)
            # THE RENDER WARM-UP: the first page after a boot paid the whole schema parse (measured
            # 781 ms for a node click against 39 ms once the caches were warm). Ask for the same
            # things a page will ask for, ONCE, in a THREAD — so the FIRST click costs what the rest
            # cost, and nothing here delays the console becoming available.
            self.warm_task = asyncio.create_task(self._warm_render_caches())
            # THE SCOPE AUDIT: it compares every server's managed_by against the LIVE guild roles,
            # and that cache exists only after Discord's READY — later than this service is built
            # (which is why the install-time audit defers). One shot, once the bot is ready.
            self.scope_task = asyncio.create_task(self._audit_scope_when_ready())

    async def _poll_upgrades(self) -> None:
        """Sample the cluster for pending upgrades and refresh the cache the render reads.

        The task lives for the service's lifetime and does NOTHING but the poll: each tick asks
        :func:`services.webservice.upgrade.console_nodes` for the current registry and lets the
        poller decide which nodes to check (newcomers, and every node on a due sweep). Every failure
        is contained — a poll that raises must never take the webservice down with it, and the
        cache simply keeps its last honest value.
        """
        from services.webservice import upgrade as upgrade_signal

        poller = upgrade_signal.UpgradePoller()
        while True:
            try:
                await poller.tick(upgrade_signal.console_nodes())
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("WebService: the upgrade check sweep failed.")
            await asyncio.sleep(poller.sample_seconds)

    async def _poll_dcs_updates(self) -> None:
        """Sample every node's DCS installation and refresh the cache the render reads.

        The task lives for the service's lifetime and does NOTHING but the poll: each tick asks
        :func:`services.webservice.dcs_update.console_nodes` for the current registry, passes the
        CONFIGURATION's declared DCS blocks (so a node without an installation costs no call at all),
        and lets the poller decide which nodes to check (newcomers, and every node on a due sweep).
        Every failure is contained — a poll that raises must never take the webservice down with it,
        and the cache simply keeps its last honest value.
        """
        from services.webservice import dcs_update

        poller = dcs_update.DcsUpdatePoller()
        while True:
            try:
                await poller.tick(dcs_update.console_nodes(), dcs_update.console_declared_dcs())
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("WebService: the DCS update check sweep failed.")
            await asyncio.sleep(poller.sample_seconds)

    async def after_dcs_update(self) -> None:
        """Re-check this node's DCS facts once an update has RETURNED — the node's own hook.

        SCHEDULED, never awaited: the node calls its ``after_dcs_update`` hooks inside the update's
        ``finally`` block, and a check makes two node calls (one of them an HTTP fetch to the
        publisher). Awaiting it here would hold the update open for the check's duration, so the
        node's "update finished" is not delayed by the console's own bookkeeping.
        """
        task = asyncio.create_task(self._recheck_dcs(self.node))
        self.dcs_tasks.add(task)
        task.add_done_callback(self.dcs_tasks.discard)

    async def _recheck_dcs(self, node) -> None:
        """Refresh the cached DCS answer for *node*, containing every failure.

        The node declared a DCS installation — it just updated one — so this states that fact instead
        of reading it back from the configuration.
        """
        from services.webservice import dcs_update

        try:
            await dcs_update.check_node(node, declared=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.log.debug("WebService: the post-update DCS check failed.", exc_info=True)

    async def _warm_render_caches(self) -> None:
        """Pre-pay the first render: parse the schemas and run the notice checks, off the boot path.

        The work itself lives in :func:`services.webservice.warmup.warm` so it can be tested without a
        service; here it is only dispatched — in a THREAD (the parse is CPU work, and ``to_thread``
        keeps it off the event loop) and with every failure contained. A console whose warm-up fails is
        exactly the console we had before: correct, and slow on the first click.
        """
        from services.webservice import warmup

        try:
            # the shell's Jinja environment (``render`` reads it off the registrar): gave it the
            # templates too, so the FIRST visit to a page does not pay its compile either
            environment = getattr(self.ui, "environment", None)
            parsed, checked, templates, seconds = await asyncio.to_thread(
                warmup.warm, self.node.config_dir, environment)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.log.exception("WebService: the render warm-up failed; the first page will pay it.")
            return
        self.log.info(f"WebService: render warm-up done — {parsed} schemas parsed, "
                      f"{checked} notices checked, {templates} templates compiled in {seconds:.1f}s.")

    async def _audit_scope_when_ready(self) -> None:
        """Run the per-server scope audit once the bot is READY.

        The audit compares free-text ``managed_by`` values against the LIVE guild role names and ids.
        Discord's READY comes AFTER this service is built, so the install-time audit defers
        (``auth.audit_scope_declarations``) and this is what finally runs it — without it, the
        diagnostic would never fire at all. READY is the gate, not a guild cache: the audit runs with
        or without one, and only its ``managed_by`` half is skipped when no guild is cached (the
        local-scope half still runs; see ``auth._live_scope_inputs``). One shot, and every failure
        contained: a console whose audit cannot run is the console we had before.
        """
        from .auth.discord_oauth import current_bot

        try:
            bot = current_bot()
            wait = getattr(bot, "wait_until_ready", None)
            if callable(wait):
                await wait()
            from . import auth as auth_api
            auth_api.audit_scope_declarations(self.app)
        except asyncio.CancelledError:
            # Not a rescue: cancellation propagates on its own, because ``CancelledError`` is a
            # ``BaseException`` and the blanket ``except Exception`` below cannot catch it. This
            # clause documents the intent for a reader, as the poller and the warm-up task do.
            raise
        except Exception:
            self.log.debug("WebService: the ready-time scope audit could not run.", exc_info=True)

    def _close_in_flight_connections(self) -> None:
        """Close the requests still open, so uvicorn's shutdown can actually finish.

        ``force_exit`` skips uvicorn's wait-for-connections loop, but ``shutdown()`` ends by awaiting
        ``wait_closed()`` on every listener, and that returns only once no connection is left. A live
        update stream never ends on its own, so without this the stop waits out the whole graceful
        timeout and then cancels the server task anyway. Closing the in-flight sockets is what makes
        that wait short: the stream sees its disconnect and ends instead of being torn down.
        """
        server_state = getattr(self.server, 'server_state', None)
        for connection in list(getattr(server_state, 'connections', ()) or ()):
            try:
                connection.transport.close()
            except Exception:
                # a connection that closed itself between the snapshot and the call is the same
                # outcome this is asking for
                continue

    @override
    async def stop(self):
        if self.scope_task:
            # one-shot, like the warm-up: end the WAIT for READY if the service stops first
            self.scope_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.scope_task
            self.scope_task = None
        if self.warm_task:
            # the warm-up is a one-shot: if the service stops while it runs, end the WAIT for it (the
            # thread itself finishes harmlessly in the background).
            self.warm_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.warm_task
            self.warm_task = None
        if self.upgrade_task:
            # the poll runs for the service's lifetime: end it with the service, and wait for the
            # cancellation so a master/agent switch cannot leave a poller sampling a stopped app.
            self.upgrade_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.upgrade_task
            self.upgrade_task = None
        if self.dcs_task:
            # the DCS poll is the same lifetime shape: end it with the service, and wait for the
            # cancellation so no poller keeps sampling a stopped app.
            self.dcs_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.dcs_task
            self.dcs_task = None
        # the node hook is registered only when the frontend ran, but unregistering an absent name is
        # a no-op — so this does not have to repeat the condition that created it.
        self.node.unregister_callback('after_dcs_update', self.name)
        for task in list(self.dcs_tasks):
            task.cancel()
        self.dcs_tasks.clear()
        if self.task:
            # the one line an operator sees when Ctrl+C reaches the bot: the web server stops
            # through this path, because it registered no handler that would swallow the keystroke
            self.log.info(f"{self.name}: stopping the web server.")
            self.server.should_exit = True
            # Explicitly trigger the shutdown of the uvicorn server
            if hasattr(self.server, 'force_exit'):
                self.server.force_exit = True
            self._close_in_flight_connections()

            # Give uvicorn a moment to shut down gracefully, then cancel if it hangs
            try:
                await asyncio.wait_for(self.task, timeout=5.0)
            except asyncio.TimeoutError:
                self.log.warning(f"{self.name}: Uvicorn did not stop gracefully, cancelling task.")
                self.task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.task
            finally:
                # Ensure sockets are closed to free the port
                if self.server.started:
                    for server in self.server.servers:
                        server.close()
                self.server = SignalFreeServer(config=self.config)
                self.task = None
                self.app = None
                self.ui = None
        # THE WEB POOL, after the listener is gone: no page can be served between the two, so a
        # connection is never handed to a request whose pool is being closed.
        await db_pool.close()
        await super().stop()

    @override
    def get_ports(self) -> dict[str, Port]:
        return {"WebService": Port(self.get_config().get('port', 9876), PortType.TCP, public=True)}
