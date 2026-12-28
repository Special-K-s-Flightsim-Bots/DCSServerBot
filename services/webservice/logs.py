"""The webservice's own log files: ``logs/access.log`` and ``logs/faillog.log``.

``access.log`` carries one line per HTTP request the service answers (any method, any path);
``faillog.log`` carries one line per refused credential attempt. Both files are owned here — the
two loggers, their rotating handlers, and the one line shape the refusals share.

BOTH LOGGERS ARE NON-PROPAGATING. Their lines must never reach the bot's root handlers
(``logs/dcssb-<node>.log`` and the console), so a missing handler means the line is dropped
rather than copied into the main log.

The file settings mirror the bot's own (``run.py``): rotation size and count come from
``main.yaml``'s ``logging`` block, and the timestamp is UTC unless ``logging.utc`` says otherwise.
"""
from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote_plus

from core.utils.os import CloudRotatingFileHandler
from starlette.requests import Request

from .site_pages import printable

__all__ = [
    "ACCESS_LOGGER", "FAIL_LOGGER", "ACCESS_PATH", "FAIL_PATH",
    "CLAIMED_CLIENT_HEADERS", "PROXIED", "DIRECT", "REDACTED_PARAMS",
    "claimed_client", "reported_client", "proxy_marker", "request_agent", "request_target",
    "redact_query", "enabled", "attach", "close", "access_line", "refusal",
]

#: the two loggers, one per file
ACCESS_LOGGER = "webservice_access"
FAIL_LOGGER = "webservice_fail"

#: the two files, relative to the bot's working directory (the bare name: the service runs on the
#: master node only, so there is no node name to tell two files apart)
ACCESS_PATH = os.path.join("logs", "access.log")
FAIL_PATH = os.path.join("logs", "faillog.log")

#: rotation defaults when ``main.yaml`` states none — the bot's own values
DEFAULT_ROTATE_SIZE = 10485760
DEFAULT_ROTATE_COUNT = 5

#: the main log's own line picture (``run.py``)
LOG_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)s\t%(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

#: The headers, in precedence order, naming the client a request CLAIMS to come from. Both are
#: caller-controlled: they only MARK the printed address as forwarded and are never read by any
#: policy — ``request.client.host`` stays the only address the busy refusal and ``api_auth`` use.
CLAIMED_CLIENT_HEADERS: tuple[str, ...] = ("cf-connecting-ip", "x-forwarded-for")

#: the marker for the address a line prints (see :func:`proxy_marker`)
PROXIED, DIRECT = "[proxied]", "[direct]"

#: Query parameter names whose VALUE is never printed in an access line: an OAuth code, a state
#: nonce, a bearer token or a key would otherwise land on disk with every request.
REDACTED_PARAMS: frozenset[str] = frozenset({
    "code", "state", "token", "access_token", "id_token", "refresh_token", "key", "api_key",
    "apikey", "secret", "password", "session", "sig", "signature",
})

#: what a redacted value is replaced with
REDACTED = "***"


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
    """``[proxied]`` when the request carries a forwarding header, ``[direct]`` otherwise."""
    if claimed_client(request) != "-":
        return PROXIED
    return DIRECT


def request_agent(request: Request) -> str:
    """The User-Agent as one printable line; a double quote becomes ``'`` so it cannot end the field."""
    return printable(request.headers.get("user-agent") or "-").replace('"', "'")


def redact_query(query: str) -> str:
    """*query* with the VALUE of every sensitive parameter replaced by ``***``.

    The query splits on ``&`` only (the real parameter delimiter); ``;`` is legal inside a value,
    so a sensitive name redacts everything after its ``=`` — semicolons included. A ``;``-segment
    of a chunk whose leading name is NOT sensitive is redacted only when that segment itself carries
    a sensitive name, and then the rest of the chunk is dropped. The parameter names keep their
    order and their spelling and every other parameter, separator and value is left as it arrived.
    A name is matched after percent-decoding and case-folded, so ``?CODE=`` and ``?%63ode=`` are the
    same parameter as ``?code=``.
    """
    if not query:
        return query
    parts: list[str] = []
    for chunk in re.split(r"(&)", query):
        if chunk == "&":
            parts.append(chunk)
            continue
        name, sep, _value = chunk.partition("=")
        if sep and unquote_plus(name).lower() in REDACTED_PARAMS:
            parts.append(f"{name}={REDACTED}")
            continue
        segments = chunk.split(";")
        redacted: str | None = None
        for index in range(1, len(segments)):
            seg_name, seg_sep, _seg_value = segments[index].partition("=")
            if seg_sep and unquote_plus(seg_name).lower() in REDACTED_PARAMS:
                redacted = ";".join([*segments[:index], seg_name]) + f"={REDACTED}"
                break
        parts.append(redacted if redacted is not None else chunk)
    return "".join(parts)


def request_target(request: Request) -> str:
    """The method's target: path plus ``?query``, as one sanitised field.

    The path is DECODED percent-encoding, so ``%0A`` would arrive as a real newline: printing it
    through :func:`printable` is what keeps one request on one log line. Sensitive query values
    (see :data:`REDACTED_PARAMS`) are redacted here, so no caller can print them by accident.
    """
    path = request.scope.get("path") or request.url.path
    query = redact_query(request.url.query)
    return printable(f"{path}?{query}" if query else path)


# --------------------------------------------------------------------------- the two log files

def _logger(name: str) -> logging.Logger:
    """The logger of one file, never propagating and always at INFO."""
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


# Non-propagating from import on, so a line is dropped when no handler is attached rather than
# reaching the root handlers (the main log, the console).
_logger(ACCESS_LOGGER)
_logger(FAIL_LOGGER)


def _logging_block(main_config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """``main.yaml``'s ``logging`` block; an empty block when absent or not a mapping."""
    block = (main_config or {}).get("logging") if isinstance(main_config, Mapping) else None
    return block if isinstance(block, Mapping) else {}


def _handler(path: str, block: Mapping[str, Any]) -> CloudRotatingFileHandler:
    """The rotating handler for *path*, shaped like the bot's main log handler."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    handler = CloudRotatingFileHandler(
        path, encoding="utf-8",
        maxBytes=block.get("logrotate_size", DEFAULT_ROTATE_SIZE),
        backupCount=block.get("logrotate_count", DEFAULT_ROTATE_COUNT))
    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATEFMT)
    if block.get("utc", True):
        formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    return handler


def _detach(logger: logging.Logger) -> None:
    """Remove and close every handler on *logger* (an idempotent re-attach, no leaked file handle)."""
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def _section(setting: Any) -> Mapping[str, Any]:
    """One file's config block; a plain boolean counts as its ``enabled`` flag."""
    if isinstance(setting, Mapping):
        return setting
    if isinstance(setting, bool):
        return {"enabled": setting}
    return {}


def enabled(setting: Any) -> bool:
    """Whether a file's block enables it: absent means on, ``enabled: false`` means off."""
    return bool(_section(setting).get("enabled", True))


def _effective(setting: Any, main: Mapping[str, Any]) -> Mapping[str, Any]:
    """The handler block for one file: its own rotation keys over ``main.yaml``'s ``logging``.

    ``utc`` comes from ``main.yaml`` only; a rotation key absent here (or ``None``) inherits the
    main block, and a key in neither falls back to the defaults in :func:`_handler`.
    """
    section = _section(setting)
    block = dict(main)
    for key in ("logrotate_size", "logrotate_count"):
        value = section.get(key)
        if value is not None:
            block[key] = value
    return block


def _attach(name: str, path: str, setting: Any, main: Mapping[str, Any]) -> None:
    logger = _logger(name)
    _detach(logger)
    if enabled(setting):
        logger.addHandler(_handler(path, _effective(setting, main)))


def attach(*, access: Any = None, fail: Any = None,
           main_config: Mapping[str, Any] | None = None) -> None:
    """(Re)attach the handlers of the two log files.

    *access* / *fail* are each file's block (``{enabled, logrotate_size, logrotate_count}``); a
    plain boolean counts as ``enabled`` and an absent block means enabled. Every key is optional:
    absent rotation keys inherit ``main.yaml``'s ``logging`` block, then the defaults. Any handler
    already on either logger is removed and closed first, so a rebuilt app or a second service in
    the same process never duplicates a line or a file handle.
    """
    block = _logging_block(main_config)
    _attach(ACCESS_LOGGER, ACCESS_PATH, access, block)
    _attach(FAIL_LOGGER, FAIL_PATH, fail, block)


def close() -> None:
    """Detach and close the handlers of both loggers."""
    for name in (ACCESS_LOGGER, FAIL_LOGGER):
        _detach(_logger(name))


# ------------------------------------------------------------------------------- writing lines

def access_line(line: str) -> None:
    """Write one access line to the access log; a failure to write is swallowed."""
    try:
        _logger(ACCESS_LOGGER).info(line)
    except Exception:
        pass


def _quoted(value: Any) -> str:
    """*value* as one printable field that cannot end its quotes."""
    return printable(value).replace('"', "'")


def refusal(request: Request, kind: str, reason: str, *, user: str | None = None,
            **fields: Any) -> None:
    """Write ONE credential-refusal line to the fail log.

    The shape is the same for every credential kind: the reported client and its marker, the kind,
    the username presented (``-`` when none was), the reason, then any extra ``key=value`` fields.
    *fields* carry numbers or short labels (``attempts_left``, ``method``, ``path``) — never a
    credential, a hash, a token, a code, a state value or a PKCE verifier. A logging failure is
    swallowed: the refusal answer must not depend on the log file.
    """
    try:
        parts = [reported_client(request), proxy_marker(request), kind, "auth refused",
                 f'user="{_quoted(user if user else "-")}"', f'reason="{_quoted(reason)}"']
        for key, value in fields.items():
            parts.append(f"{key}={_quoted(value)}")
        _logger(FAIL_LOGGER).info(" ".join(parts))
    except Exception:
        pass
