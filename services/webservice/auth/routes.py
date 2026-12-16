"""``/auth/login`` and ``/auth/logout`` — absolute constant paths, declared PUBLIC.

THE PATHS ARE CONSTANTS, not a prefix from config and not derived from a request. The point made
for the OAuth callback holds for the whole ``/auth`` area: a route
registered inside a router whose prefix comes from a user-editable config file silently moves the
moment somebody edits that file, while the developer-portal redirect URI and the session cookie's
``Path`` still point at the old path. :data:`LOGIN_PATH` and :data:`LOGOUT_PATH` are what the form
posts to, what the logout redirect is built from, and what the tests assert against the registered
``route.path``.

WHY THE LOGIN POST CARRIES A CSRF TOKEN. It is a cookie-authenticated write like any other; without
the token an attacker's page could submit a login (a "login CSRF") and bind the victim's browser to
the attacker's account. The GET mints the token into the session, which is why the login form is
one of the few pages allowed to set a cookie on first render.

THE LOGIN PAGE IS PUBLIC. It has to be — it is the door. It is declared ``PUBLIC`` explicitly at
registration (:func:`capabilities`), because with the app-level deny-by-default gate an undeclared
route is refused, so a forgotten declaration would lock the login page out rather than open it.

THE REFUSAL MESSAGE IS GENERIC. The reason (no session / unknown user / bad password) is logged by
the backend and never rendered, so the page cannot be used to enumerate accounts.

THE LOGIN STARTS A FRESH SESSION. ``request.session.clear()`` runs immediately before the identity
reference is written — the same order the Discord callback uses. Without it the value the browser
carried in (a planted or leaked signed cookie on a shared machine, a phishing handoff) would be the
value that is authenticated after the victim signs in: session fixation.
"""
from __future__ import annotations

import asyncio
import logging
import unicodedata
import weakref

from dataclasses import dataclass
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import i18n, mount, permissions, session
from ..api_auth import request_client
from . import discord_oauth

__all__ = ["LOGIN_PATH", "LOGOUT_PATH", "LOGIN_ALIAS", "LOGOUT_ALIAS", "LOGIN_TEMPLATE",
           "LOGIN_SIMPLE_TEMPLATE", "LOGIN_PAGE_STYLES", "login_page_style",
           "FAILED_LOGIN_MESSAGE",
           "PASSWORD_DOOR_DISABLED_MESSAGE", "LoginDoors", "doors_for_manager", "login_doors",
           "login_redirect", "discord_auto_start", "capabilities", "add_routes", "discord_link",
           "render_login_page"]

log = logging.getLogger(__name__)

#: How many password checks may run at once. The KDF is CPU-bound and the service runs a single
#: worker, so an unbounded thread pool would let a burst of sign-ins saturate every core; two keeps
#: one sign-in snappy while the rest queue behind the limiter.
MAX_CONCURRENT_PASSWORD_CHECKS = 2

#: One semaphore per event loop, created on first use: the app is rebuilt on a takeover and each
#: loop owns its own primitives, so a module-level one would be bound to a loop that may be gone.
_PASSWORD_CHECK_LIMITS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _password_check_limit() -> asyncio.Semaphore:
    """The running loop's semaphore bounding concurrent (threaded) password checks."""
    loop = asyncio.get_running_loop()
    limit = _PASSWORD_CHECK_LIMITS.get(loop)
    if limit is None:
        limit = _PASSWORD_CHECK_LIMITS[loop] = asyncio.Semaphore(MAX_CONCURRENT_PASSWORD_CHECKS)
    return limit

#: absolute, constant, shared by the route, the form and the tests (never a config prefix)
LOGIN_PATH = "/auth/login"
LOGOUT_PATH = "/auth/logout"

#: bookmarkable aliases of the two doors, answered as redirects to the paths above. A bookmark, a
#: document or a hand-typed address reaches these; the FORM's own action and its CSRF field stay on
#: :data:`LOGIN_PATH`, so a redirect is the whole of what they need.
LOGIN_ALIAS = "/login"
LOGOUT_ALIAS = "/logout"

#: the shell template that renders the form (read by the shell's ONE Jinja environment)
LOGIN_TEMPLATE = "login.html"

#: the plain variant of the same page: the same doors, form and controls on the shell's own ground,
#: without the scene, the canvas or the script. Selected by ``auth.login_page: simple``; the fancy
#: page stays the default, so an installation that never sets the key is unchanged.
LOGIN_SIMPLE_TEMPLATE = "login_simple.html"

#: the config values ``auth.login_page`` accepts. ``fancy`` is the shipped page; ``simple`` is the
#: plain one. Anything else falls back to ``fancy`` here — the schema already refuses it at startup,
#: so this is the second, defensive reading for a config handed straight to the app.
LOGIN_PAGE_STYLES = ("fancy", "simple")

#: the one sentence a refused login shows. It names no mechanism and no reason. Wrapped for
#: translation (the marker is an identity, so the runtime value is still this English sentence).
FAILED_LOGIN_MESSAGE = i18n._("Sign-in failed. Check your username and password and try again.")

#: the sentence a client sees once its address has spent the failed-attempt budget. It states the
#: wait, never whether a username exists — the same rule as the refusal above.
THROTTLED_LOGIN_MESSAGE = i18n._(
    "Too many failed sign-in attempts. Wait {seconds} seconds and try again.")

#: What the page says when the console is configured HTTPS-only but this request arrived over plain
#: HTTP. Nothing was refused in that case: the sign-in succeeds, the cookie is marked Secure, and a
#: browser then declines to send it back — so the next request lands here again and the page looks
#: dead (dead language control, dead form). Naming the mismatch is the only observable difference.
#: Behind a reverse proxy the scheme is the one the proxy forwards (uvicorn trusts X-Forwarded-Proto
#: from a loopback peer), so a correctly terminated install does not see this.
HTTPS_MISMATCH_MESSAGE = i18n._(
    "This console is set to HTTPS-only (session.https_only), but it was opened over plain HTTP, so "
    "the browser will not keep the sign-in cookie. Open it over https://, or set "
    "session.https_only: false in config/services/webservice.yaml.")

#: what a direct POST to the password door is refused with when no username/password backend is
#: enabled. A REFUSAL, not a login attempt: the door is off, so the request never reaches a
#: credential check. (It flows through the ONE refusal handler, so a non-browser caller keeps the
#: JSON shape and a browser gets the door it can actually use.)
PASSWORD_DOOR_DISABLED_MESSAGE = ("This console does not accept a username and password sign-in "
                                  "(no username/password backend is enabled).")

#: where the site root is (logout lands here; ``auth.discord.auto_start`` is the one case where it
#: lands on the login page instead — see the logout route)
SITE_ROOT = "/"

_STATE_ATTR = "webui_auth"


@dataclass(frozen=True, slots=True)
class LoginDoors:
    """WHICH sign-in methods this installation offers — the ONE value the page renders from.

    Built from the ENABLED BACKENDS (:func:`doors_for_manager`), never from a second reading of the
    config keys: the backends ARE the resolved configuration (``auth.local.enabled``,
    ``auth.breakglass.enabled``, ``auth.discord.enabled``) and they are also what the server
    enforces with, so the page and the server cannot disagree about which doors exist.

    ``password`` covers the local backend AND break-glass: both accept a username and password on
    the SAME ``/auth/login`` route, so a form the server would accept must be offered.
    """

    discord: bool = False
    password: bool = False

    @property
    def count(self) -> int:
        """How many doors exist (0, 1 or 2). The template uses it for the single-door layout."""
        return int(self.discord) + int(self.password)

    @property
    def both(self) -> bool:
        """Whether BOTH doors exist — the only case that carries the recommended/fallback framing."""
        return self.discord and self.password

    @property
    def none(self) -> bool:
        """Whether no door exists at all (a legitimate mid-configuration state, never a crash)."""
        return not (self.discord or self.password)

    @property
    def status_text(self) -> str:
        """The top bar's pill: a sentence that is TRUE of this configuration.

        It must never claim Discord is enabled when it is not, so it is derived from the same two
        booleans the layout is derived from.
        """
        if self.both:
            return i18n._("Discord and local sign-in enabled")
        if self.discord:
            return i18n._("Discord sign-in enabled")
        if self.password:
            return i18n._("Local sign-in enabled")
        return i18n._("No sign-in method enabled")


def doors_for_manager(manager) -> LoginDoors:
    """The doors the identity layer actually has (defensive: a manager without backends has none)."""
    if manager is None:
        return LoginDoors()
    lookup = getattr(manager, "backend", None)
    discord = bool(callable(lookup) and lookup(discord_oauth.BACKEND_NAME) is not None)
    password = bool(tuple(getattr(manager, "password_backends", ()) or ()))
    return LoginDoors(discord=discord, password=password)


def login_doors(source) -> LoginDoors:
    """The doors of the application behind *source* (a ``Request`` or an ``app.state``).

    ONE value, one owner: the login page renders from it, the login POST is refused against it and
    a refused page decides which door to send an anonymous browser to from it.
    """
    state = getattr(getattr(source, "app", None), "state", None) or source
    return doors_for_manager(getattr(state, _STATE_ATTR, None))


def login_redirect(request: Request) -> RedirectResponse | None:
    """Where an anonymous browser is sent when a guarded PAGE refused it, or ``None``.

    ``None`` means no identity layer is installed, so there is no door to send anyone to (the
    caller renders a page instead of redirecting into a 404).

    The visitor gets the LOGIN PAGE — the one page that renders every door this installation has —
    carrying the path and the surface they were refused on. ``auth.discord.auto_start: true`` is the
    one exception: it sends them STRAIGHT INTO THE SIGN-IN FLOW instead, through the existing start
    route, because a deployment that offers Discord and nothing else may prefer to skip the click.
    A hand-built authorize URL here would be a second, divergent path: the start route is what mints
    the single-use ``state`` and its session cookie.
    """
    manager = getattr(getattr(request.app, "state", None), _STATE_ATTR, None)
    if manager is None:
        return None
    # the path only: the query string is attacker-controlled and is never reflected
    path = request.scope.get("path", "/") or "/"
    landing = quote(path, safe="/")
    if discord_auto_start(manager):
        # the OAuth flow carries only its target: the surface is the target's own (``discord_start``
        # validates it with the same rule), so the flow keeps its one callback route and its one
        # redirect URI built from ``auth.public_base_url``
        return RedirectResponse(f"{discord_oauth.START_PATH}?next={landing}", status_code=302)
    # the surface the visitor was refused on travels beside the target, so the door returns them
    # into THAT surface and never into another one (a console login lands in the console, a site
    # login lands in the site)
    surface = quote(mount.surface_of(path, app=request.app), safe="/")
    return RedirectResponse(f"{LOGIN_PATH}?next={landing}&surface={surface}", status_code=303)


def discord_auto_start(manager) -> bool:
    """Whether a refused page jumps straight into the Discord flow instead of the login page.

    True only when Discord is the ONLY door and ``auth.discord.auto_start`` is exactly ``true``:
    with a password door present the login page is where the visitor picks, and the console never
    auto-picks a door for them. The value is read from the RESOLVED backend (the settings the
    backend was built with), never from the YAML a second time.
    """
    doors = doors_for_manager(manager)
    if not doors.discord or doors.password:
        return False
    lookup = getattr(manager, "backend", None)
    backend = lookup(discord_oauth.BACKEND_NAME) if callable(lookup) else None
    return bool(getattr(backend, "auto_start", False))


def capabilities() -> dict[str, str]:
    """The capability declaration for the paths this module registers (see the registrar).

    The two Discord OAuth paths are declared here, in the shell's own declaration, because they are
    part of the same door: the start path and the callback are PUBLIC by decision (the gate is deny
    by default, so a forgotten declaration would lock the login flow out rather than open it).
    """
    declared = {LOGIN_PATH: permissions.PUBLIC, LOGOUT_PATH: permissions.PUBLIC,
                LOGIN_ALIAS: permissions.PUBLIC, LOGOUT_ALIAS: permissions.PUBLIC}
    declared.update(discord_oauth.capabilities())
    return declared


def add_routes(router: APIRouter) -> APIRouter:
    """Add the auth routes to *router* (the shell's own router) and return it.

    The routes are added to the shell's router **directly**, never by ``include_router`` on a nested
    one. On the pinned FastAPI a nested include appends an ``_IncludedRouter`` wrapper that carries
    no ``.path``, so the shell's own routes would disappear from the registrar's enumeration -- the
    one source of truth the CSRF pin and the nav/route tests read. Flat is what keeps them visible.
    """

    @router.get(LOGIN_ALIAS)
    async def login_alias(request: Request):
        """``GET /login`` — a ``303`` to :data:`LOGIN_PATH`, query string carried through.

        The value handed on is not re-validated here: the form's own route sanitises ``next`` and
        ``surface`` (``_safe_next``), and this address only ever redirects into it. Re-validating
        would give the open-redirect rule a second spelling, one of which would eventually drop it.
        """
        query = request.url.query
        return RedirectResponse(f"{LOGIN_PATH}?{query}" if query else LOGIN_PATH,
                                status_code=303)

    @router.get(LOGOUT_ALIAS)
    async def logout_alias(request: Request):
        """``GET /logout`` — a ``303`` to :data:`LOGOUT_PATH`.

        The door is POST-only (a POST is what a token protects), so a ``GET`` here is not the
        sign-out itself: it points the caller at the address that is, which then answers ``405``
        rather than the ``404`` a bookmark used to get.
        """
        return RedirectResponse(LOGOUT_PATH, status_code=303)

    @router.get(LOGIN_PATH, response_class=HTMLResponse)
    async def login_form(request: Request, next: str = SITE_ROOT, surface: str = ""):
        return _render_login(request, next_url=_safe_next(next, surface=surface, app=request.app))

    @router.post(LOGIN_PATH, response_class=HTMLResponse, dependencies=[Depends(session.csrf_protect)])
    async def login_submit(request: Request):
        manager = _manager(request)
        # THE SERVER ENFORCES THE SAME DOORS THE PAGE RENDERS. A direct POST while no
        # username/password backend is enabled is REFUSED before any credential is looked at: the
        # page never offers a door the server would refuse, and the server never accepts one the
        # configuration turned off.
        if not login_doors(request).password:
            log.warning("auth: refusing %s %s - no username/password backend is enabled "
                        "(auth.local.enabled is not true and break-glass is off)",
                        request.method, request.url.path)
            raise HTTPException(status_code=403, detail=PASSWORD_DOOR_DISABLED_MESSAGE)

        form = await request.form()
        username = str(form.get("username") or "").strip()
        password = str(form.get("password") or "")
        next_url = _safe_next(form.get("next"), surface=form.get("surface"), app=request.app)

        # THE THROTTLE ANSWERS BEFORE A CREDENTIAL IS LOOKED AT. The password check is expensive by
        # design (PBKDF2, 600 000 iterations), so an address that has spent its budget is refused
        # without paying for it — which is also what stops a scripted flood from burning the CPU.
        from . import login_throttle
        throttle = login_throttle(request)
        client = request_client(request)
        if throttle.is_locked(client):
            seconds = throttle.seconds_left(client)
            log.warning("auth: refusing %s %s - this client is locked out for another %s second(s) "
                        "after too many failed sign-ins", request.method, request.url.path, seconds)
            response = _render_login(request, next_url=next_url,
                                     error=THROTTLED_LOGIN_MESSAGE.format(seconds=seconds),
                                     status_code=429)
            response.headers["Retry-After"] = str(seconds)
            return response

        # The KDF runs OFF the event loop and only a couple at a time: it is CPU-bound, so on the
        # single worker a dozen concurrent sign-ins would otherwise stall every other request.
        async with _password_check_limit():
            identity = await anyio.to_thread.run_sync(manager.login, request, username, password)
        if identity is None:
            # the reason is already in the log, twice: the backend names it, and nothing here
            # echoes it back
            throttle.record_failure(client)
            log.info("auth: login refused for %s %s", request.method, request.url.path)
            return _render_login(request, next_url=next_url, error=FAILED_LOGIN_MESSAGE,
                                 status_code=401)
        throttle.reset(client)

        from . import set_session_identity
        # SESSION FIXATION: nothing the browser carried BEFORE the login may survive into the
        # authenticated session. Without the clear, a signed cookie an attacker planted (shared
        # machine, a handoff) is authenticated by the victim's login with the very same value. The
        # landing target was read above, before the clear. Same order as the OAuth callback
        # (``discord_oauth.discord_callback``): clear, then write the identity reference.
        request.session.clear()
        set_session_identity(request, identity)
        log.info("auth: %r signed in via the %s backend", identity.subject, identity.backend)
        return RedirectResponse(next_url, status_code=303)

    @router.post(LOGOUT_PATH, dependencies=[Depends(session.csrf_protect)])
    async def logout(request: Request):
        identity = _manager(request).authenticate(request)
        from . import clear_session_identity
        clear_session_identity(request)
        request.session.clear()

        # WHERE SIGNING OUT LANDS. THE WAY OUT IS THE SITE ROOT, NEVER THE CONSOLE'S OWN MOUNT.
        # ``"/"`` is the installation's site root in BOTH mount modes: with no site served, ``/`` IS
        # the console's start page. ``mount.url(SITE_ROOT)`` is the CONSOLE's own root instead (it
        # answers ``/console/`` while a site owns ``/``), and that root refuses an anonymous visitor
        # and redirects it to the login page — which is what would park the visitor on the door. The
        # login page is a page a visitor arrives at AFTER being refused, not one they are parked on.
        # The ONE exception is ``auth.discord.auto_start``: there the root bounces an anonymous
        # visitor straight back into the OAuth flow (see login_redirect), so signing out at the root
        # would sign the person in again before the page finished. That configuration lands on the
        # login page instead: it is PUBLIC, it never bounces, and it offers the door again.
        destination = (LOGIN_PATH if discord_auto_start(_manager(request)) else SITE_ROOT)
        response = RedirectResponse(destination, status_code=303)
        # delete the cookie the LOGIN actually set: the effective name comes from the installed
        # middleware's settings, never from a name of our own (session.SESSION_COOKIE is only the
        # default and a deployment may have changed it)
        response.delete_cookie(_cookie_name(request), path="/")
        log.info("auth: %r signed out", identity.subject if identity else "<anonymous>")
        return response

    # the second door: the Discord OAuth start and callback routes (PUBLIC, declared above)
    discord_oauth.add_routes(router)
    return router


def discord_link(request: Request, next_url: str) -> str | None:
    """The login page's "Sign in with Discord" target, or ``None`` when that backend is disabled.

    The control is rendered ONLY when the backend is enabled: a button that leads to a 404 page is
    worse than no button, and the local username/password form stays exactly as it was (it is the
    fallback for a headless/DummyBot install and for the day Discord is the thing that broke).
    """
    manager = getattr(getattr(request.app, "state", None), "webui_auth", None)
    if manager is None or manager.backend(discord_oauth.BACKEND_NAME) is None:
        return None
    return f"{discord_oauth.START_PATH}?next={quote(next_url, safe='/')}"


# --------------------------------------------------------------------------- helpers

def _cookie_name(request: Request) -> str:
    """The cookie name the session middleware was installed with."""
    settings = getattr(request.app.state, "webui_session_settings", None) or {}
    return str(settings.get("cookie_name") or session.SESSION_COOKIE)


def _manager(request: Request):
    manager = getattr(request.app.state, _STATE_ATTR, None)
    if manager is None:
        # the routes are registered with the shell, so this cannot happen on an installed app;
        # fail closed and loudly rather than raising AttributeError into a 500
        log.error("auth: no identity layer on the application, refusing %s %s",
                  request.method, request.url.path)
        raise HTTPException(status_code=503, detail="The admin web UI identity layer is not "
                                                    "installed.")
    return manager


def _safe_next(value, *, surface: str = "", app=None) -> str:
    """A local path inside the surface that started the login, or that surface's root.

    Never an absolute URL, never protocol-relative (``//``) and never a value carrying control
    characters.

    The value arrives from a query string or a form, so it is attacker-controlled: an unchecked
    ``next`` is an open redirect sitting on a page users reach right after typing a password.

    CONTROL CHARACTERS ARE REMOVED, then the result is re-validated -- the same rule the view layer
    applies to every URL-shaped input (``readmodels.views._clean``): a control character (Unicode
    category ``C*``: the C0/C1 sets, DEL, the invisible formatting characters) is part of no path,
    and this value is echoed into a ``Location`` header and into the login form's hidden field. The
    strip happens BEFORE the ``//`` check, so a CR/LF cannot be used to smuggle a protocol-relative
    target past it. Escaping is left to the response layer (Starlette percent-encodes ``Location``);
    this is about the value we carry, not about encoding it here.
    """
    surface = _return_surface(surface, value, app=app)
    if not isinstance(value, str) or not value:
        return mount.surface_root(surface)
    cleaned = "".join(char for char in value
                      if not unicodedata.category(char).startswith("C"))
    if not cleaned.startswith("/") or cleaned.startswith("//") or "\\" in cleaned:
        return mount.surface_root(surface)
    target = cleaned.split("?", 1)[0].split("#", 1)[0]
    if not _inside(target, surface):
        return mount.surface_root(surface)
    return cleaned


def _return_surface(surface, target, *, app=None) -> str:
    """The mount a return target is confined to: *surface* when it names one, else the target's own.

    A surface this installation does not serve is ignored, so a crafted parameter can neither widen
    the accepted set nor pick a mount that does not exist.
    """
    allowed = mount.return_prefixes(app) if app is not None else ("/",)
    candidate = str(surface or "").strip()
    if candidate in allowed:
        return candidate
    return mount.surface_of(target if isinstance(target, str) else "", app=app) if app is not None \
        else "/"


def _inside(path: str, surface: str) -> bool:
    """Whether *path* lies under *surface* (a mount is a whole segment, not a string prefix)."""
    if not surface or surface == "/":
        return path.startswith("/")
    return path == surface or path.startswith(surface + "/")


def login_page_style(source) -> str:
    """The login page variant this installation configured: ``fancy`` or ``simple``.

    Read from the service's own config on the application (``app.state.webui_config``), the same
    place the Settings page reads it from. ``fancy`` is the default AND the fallback: an unset key,
    an empty value or anything the schema would refuse renders the shipped page rather than raising
    in the one route that must always be reachable.
    """
    state = getattr(getattr(source, "app", None), "state", None) or source
    config = getattr(state, "webui_config", None) or {}
    value = str(((config.get("auth") or {}).get("login_page")) or "").strip().lower()
    return value if value in LOGIN_PAGE_STYLES else "fancy"


def render_login_page(request: Request, *, next_url: str = SITE_ROOT, error: str | None = None,
                      status_code: int = 200) -> HTMLResponse:
    """The console's REAL sign-in page, rendered through its one template and one doors value.

    PUBLIC on purpose: the OAuth routes render their refusal/cancel page through THIS function
    (``discord_oauth.error_page``), so the cancel page shows the same chrome, the same status pill
    and the same config-driven DOORS as ``GET /auth/login``. A second, hand-built page is how the
    cancel page came to advertise a username/password door an installation can have turned off.

    ``error`` is a GENERIC sentence; the reason a sign-in was refused belongs in the log.
    """
    # A console marked HTTPS-only that is opened over plain HTTP cannot hold a sign-in: its cookie
    # is Secure and the browser will not send it back. Say so on the page rather than letting the
    # visitor retype a correct password into what looks like a dead form.
    if error is None:
        settings = getattr(getattr(getattr(request, 'app', None), 'state', None),
                           'webui_session_settings', None) or {}
        if settings.get('https_only') and request.url.scheme != 'https':
            error = HTTPS_MISMATCH_MESSAGE
    # THE DOORS are what the page is built from, and they are read from the SAME backends the
    # server enforces against (see LoginDoors).
    doors = login_doors(request)
    # The token is minted ONLY where a form will render it: a page that renders no form must not set
    # a session cookie (and with the password door off there is no form at all). The token field
    # still exists in the template, so StrictUndefined stays satisfied.
    token = session.get_csrf_token(request) if doors.password else ""
    # Rendered in the visitor's OWN language (the login page is where a choice is first wanted) and,
    # being a full document with its own chrome, it carries the shell's language control too.
    from .. import readmodels
    state = getattr(getattr(request, 'app', None), 'state', None)
    try:
        fleet_servers = readmodels.servers(readmodels.console_source(state))[:3]
    except Exception:
        fleet_servers = []
    template = LOGIN_SIMPLE_TEMPLATE if login_page_style(request) == "simple" else LOGIN_TEMPLATE
    html = i18n.render(
        request, template,
        login_path=LOGIN_PATH, csrf_field=session.CSRF_FIELD, csrf_token=token,
        next_url=next_url, surface=mount.surface_of(next_url, app=request.app),
        error=error, doors=doors,
        fleet_servers=fleet_servers,
        discord_url=discord_link(request, next_url) if doors.discord else None,
        discord_label=discord_oauth.CONTROL_LABEL, discord_scope=discord_oauth.SCOPE)
    return HTMLResponse(html, status_code=status_code)


def _render_login(request: Request, *, next_url: str = SITE_ROOT, error: str | None = None,
                  status_code: int = 200) -> HTMLResponse:
    """The login route's own renderer (one implementation — see :func:`render_login_page`)."""
    return render_login_page(request, next_url=next_url, error=error, status_code=status_code)
