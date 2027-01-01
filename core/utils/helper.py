from __future__ import annotations

import aiohttp
import asyncio
import base64
import builtins
import certifi
import ctypes
import functools
import hashlib
import importlib
import inspect
import json
import keyword
import logging
import luadata
import os
import pkgutil
import re
import secrets
import ssl
import string
import sys
import tempfile
import threading
import time
import traceback
import unicodedata

from collections.abc import Mapping
from copy import deepcopy
from core.data.const import Port
from croniter import croniter
from datetime import datetime, timedelta, timezone, tzinfo
from difflib import unified_diff
from importlib import import_module
from lupa.lua51 import LuaSyntaxError
from packaging.version import InvalidVersion, parse
from pathlib import Path
from typing import TYPE_CHECKING, Generator, Iterable, Callable, Any, Coroutine
from urllib.parse import urlparse

from core.utils.yaml_helper import new_yaml
from pykwalify.errors import SchemaError
from ruamel.yaml.error import MarkedYAMLError

if TYPE_CHECKING:
    from core import ServerProxy, DataObject, Node
    from services.servicebus import ServiceBus

__all__ = [
    "parse_time",
    "player_slots",
    "is_in_timeframe",
    "is_match_daystate",
    "str_to_class",
    "format_string",
    "sanitize_string",
    "convert_time",
    "format_time",
    "format_period",
    "slugify",
    "alternate_parse_settings",
    "DEFAULT_SERVER_NAME",
    "stated_server_name",
    "is_stated_server_name",
    "exception_to_dict",
    "rebuild_exception",
    "ReprException",
    "get_all_players",
    "is_ucid",
    "get_presets",
    "get_preset",
    "is_valid_url",
    "is_github_repo",
    "matches_cron",
    "dynamic_import",
    "async_cache",
    "cache_with_expiration",
    "asyncio_run",
    "ThreadSafeDict",
    "SettingsDict",
    "RemoteSettingsDict",
    "tree_delete",
    "deep_merge",
    "update_in_place",
    "hash_password",
    "run_parallel_nofail",
    "safe_set_result",
    "evaluate",
    "for_each",
    "YAMLError",
    "DictWrapper",
    "default_serializer",
    "format_dict_pretty",
    "show_dict_diff",
    "to_valid_pyfunc_name",
    "pg_interval_to_seconds",
    "is_remote_path",
    "get_latest_postgres_version",
    "get_latest_python_version",
    "is_major_version_change",
    "upgrade_message"
]

logger = logging.getLogger(__name__)


def player_slots(max_players: Any) -> int:
    """The number of slots a real player can take.

    The bot's own observer client always holds one slot of ``settings.maxPlayers``, so a server
    that advertises the configured maximum is offering a seat nobody can join. Never below one, so
    a missing or nonsensical value still renders a usable ceiling.
    """
    try:
        configured = int(max_players)
    except (TypeError, ValueError):
        configured = 1
    return max(configured - 1, 1)


def parse_time(time_str: str, tz: tzinfo = None) -> datetime:
    fmt, time_str = ('%H:%M', time_str.replace('24:', '00:')) \
        if time_str.find(':') > -1 else ('%H', time_str.replace('24', '00'))
    ret = datetime.strptime(time_str, fmt)
    if tz is not None:
        ret = ret.replace(tzinfo=tz)
    return ret


def is_in_timeframe(time: datetime, timeframe: str, tz: tzinfo = None) -> bool:
    """
    Check if a given time falls within a specified timeframe.

    :param time: The time to check.
    :type time: datetime
    :param timeframe: The timeframe to check against. Format: 'HH:MM-HH:MM' or 'HH:MM'.
    :type timeframe: str
    :param tz: timezone to be used
    :type tz: datetime.tzinfo
    :return: True if the time falls within the timeframe, False otherwise.
    :rtype: bool
    """
    pos = timeframe.find('-')
    if pos != -1:
        start_time = parse_time(timeframe[:pos], tz).replace(year=time.year, month=time.month, day=time.day,
                                                             second=0, microsecond=0)
        end_time = parse_time(timeframe[pos + 1:], tz).replace(year=time.year, month=time.month, day=time.day,
                                                               second=0, microsecond=0)
        if end_time <= start_time:
            end_time += timedelta(days=1)
    else:
        start_time = end_time = parse_time(timeframe, tz).replace(year=time.year, month=time.month, day=time.day,
                                                                  second=0, microsecond=0)
    check_time = time.replace(second=0, microsecond=0)
    if tz:
        check_time = check_time.astimezone(tz=tz)
    return start_time <= check_time <= end_time


def is_match_daystate(time: datetime, daystate: str) -> bool:
    """
    Check if the given time matches the daystate.

    :param time: The datetime object representing the time to check.
    :param daystate: A string that defines the daystate for each weekday.
    :return: True if the daystate for the given time's weekday is 'Y', False otherwise.

    """
    state = daystate[time.weekday()]
    return state.upper() == 'Y'


def str_to_class(name: str):
    """
    Get a class from a string representation.

    :param name: The string representation of the class, in the format `module_name.ClassName`.
    :return: The class object if found, None otherwise.
    """
    module_name, _, class_name = name.rpartition('.')
    try:
        module = import_module(module_name) if module_name else builtins
        return getattr(module, class_name)
    except AttributeError:
        return None


def format_string(string_: str, default_: str | None = None, **kwargs) -> str:
    """
    Format the given string using the provided keyword arguments.

    :param string_: The string to be formatted.
    :param default_: The default value to be used when a variable is None. If not provided, an empty string will be used.
    :param kwargs: Keyword arguments to be used for formatting.
    :return: The formatted string.
    """
    class NoneFormatter(string.Formatter):
        def format_field(self, value, spec):
            if not isinstance(value, bool) and not value:
                spec = ''
                value = default_ or ''
            elif isinstance(value, list):
                value = repr(value)
            elif isinstance(value, dict):
                value = json.dumps(value)
            elif isinstance(value, bool):
                value = str(value)
            elif isinstance(value, datetime) and value.tzinfo:
                value = value.astimezone(timezone.utc).replace(tzinfo=None)
            return super().format_field(value, spec)

        def get_value(self, key, args, kwargs):
            if isinstance(key, int):
                return args[key]
            elif key in kwargs:
                return kwargs[key]
            else:
                return "{" + key + "}"

    try:
        string_ = NoneFormatter().format(string_, **kwargs)
    except (KeyError, TypeError):
        string_ = ""
    except IndexError as ex:
        logger.exception(ex)
    return string_


def sanitize_string(s: str) -> str:
    # Replace single and double quotes, semicolons and backslashes
    s = re.sub(r"[\"';\\]", "", s)

    # Replace comment sequences
    s = re.sub(r"--|/\*|\*/", "", s)

    return s

SECONDS_IN_MINUTE = 60
SECONDS_IN_HOUR = SECONDS_IN_MINUTE * 60
SECONDS_IN_DAY = SECONDS_IN_HOUR * 24
SECONDS_IN_YEAR = SECONDS_IN_DAY * 365

TIME_LABELS = [("y", "year"), ("d", "day"), ("h", "hour"), ("m", "minute")]


def format_time_units(units, label_single, label_plural=None):
    label = label_single if units == 1 else (label_plural or label_single + "s")
    return f"{units} {label}"


def process_time(seconds, time_unit_seconds, retval, label_symbol, label_single, colon_format=False):
    units, seconds = calculate_time(time_unit_seconds, seconds)
    if units != 0:
        if len(retval):
            if colon_format:
                retval += ":"
            else:
                retval += " "
        formatted_time = format_time_units(units, label_single) if not colon_format else f"{units:02d}{label_symbol}"
        retval += formatted_time
    return seconds, retval


def calculate_time(units_of_time, total_seconds):
    units = int(total_seconds / units_of_time)
    remaining_seconds = total_seconds - units * units_of_time
    return units, remaining_seconds


def convert_time_and_format(seconds: int, colon_format=False):
    retval = ""
    for label_symbol, label_single in TIME_LABELS:
        time_unit_seconds = globals()["SECONDS_IN_" + label_single.upper()]
        seconds, retval = process_time(seconds, time_unit_seconds, retval, label_symbol, label_single, colon_format)
    if colon_format:
        retval = f"{retval}:{seconds:02d}s" if retval else f"{seconds:02d}s"
    else:
        retval += f" {format_time_units(seconds, 'second')}" if seconds > 0 else ""
    return retval


def convert_time(seconds: int):
    """
    Converts the given number of seconds into a formatted string representation of time.

    :param seconds: The number of seconds to be converted into time representation.
    :return: The formatted string representation of time.
    """
    retval = convert_time_and_format(int(seconds), True)
    return retval


def format_time(seconds: int):
    """
    Format the given number of seconds into a human-readable format.

    :param seconds: The number of seconds to be formatted.
    :return: The formatted time string in HH:MM:SS format.
    """
    return convert_time_and_format(int(seconds), False)


def format_period(period: str) -> str:
    if period == 'day':
        return 'Daily'
    else:
        return period.capitalize() + 'ly'


def slugify(value, allow_unicode=False):
    """
    Taken from https://github.com/django/django/blob/master/django/utils/text.py
    Convert to ASCII if 'allow_unicode' is False. Convert spaces or repeated
    dashes to single dashes. Remove characters that aren't alphanumerics,
    underscores, or hyphens. Convert to lowercase. Also strip leading and
    trailing whitespace, dashes, and underscores.
    """
    value = str(value)
    if allow_unicode:
        value = unicodedata.normalize('NFKC', value)
    else:
        value = unicodedata.normalize('NFKD', value).encode('ascii', 'ignore').decode('ascii')
    value = re.sub(r'[^\w\s-]', '', value.lower())
    return re.sub(r'[-\s]+', '-', value).strip('-_')


#: The name DCS writes into a serverSettings.lua that was never named.
DEFAULT_SERVER_NAME = 'DCS Server'


def stated_server_name(settings, *, clean_parse: bool = True) -> str | None:
    """The server name *settings* states, or ``None`` when it states none.

    A name counts as stated only when the file was read by the luadata parser (``clean_parse``)
    and the value is a non-empty string after strip that is neither the default literal
    :data:`DEFAULT_SERVER_NAME` nor the reserved ``n/a`` marker.
    """
    if not clean_parse or not isinstance(settings, Mapping):
        return None
    name = settings.get('name')
    return name.strip() if _is_stated_name(name) else None


def is_stated_server_name(name: Any) -> bool:
    """Whether *name* on its own is a stated server name (see :func:`stated_server_name`)."""
    return _is_stated_name(name)


def _is_stated_name(name: Any) -> bool:
    if not isinstance(name, str):
        return False
    name = name.strip()
    return bool(name) and name not in (DEFAULT_SERVER_NAME, 'n/a')


def alternate_parse_settings(path: str):
    def parse(value: str) -> int | str | bool:
        if value.startswith('"'):
            return value[1:-1]
        elif value == 'true':
            return True
        elif value == 'false':
            return False
        else:
            return int(value)

    exp1 = re.compile(r'cfg\["(?P<key>.*)"\] = (?P<value>.*)')
    exp2 = re.compile(r'cfg\["(?P<key1>.*)"\]\[(?P<key2>.*)\] = (?P<value>.*)')

    settings = dict()
    with open(path, mode='r', encoding='utf-8') as infile:
        for idx, line in enumerate(infile.readlines()):
            if idx == 0:
                continue
            match = exp2.search(line)
            if match:
                if match.group('key2').isnumeric():
                    settings[match.group('key1')].insert(int(match.group('key2')) - 1, parse(match.group('value')))
                else:
                    settings[match.group('key1')][parse(match.group('key2'))] = parse(match.group('value'))
            else:
                match = exp1.search(line)
                if match:
                    if match.group('value') == "{}":
                        if match.group('key') == 'missionList':
                            settings['missionList'] = list()
                        else:
                            settings[match.group('key')] = dict()
                    else:
                        settings[match.group('key')] = parse(match.group('value'))
    return settings


def exception_to_dict(e: BaseException) -> dict[str, Any]:
    """Return a JSON-friendly dict representation of an exception."""
    payload: dict[str, Any] = {
        'class': f'{e.__class__.__module__}.{e.__class__.__name__}',
        'message': str(e),
        'traceback': traceback.format_exception_only(type(e), e),
        'args': list(e.args),
    }

    # Pull out useful OSError / socket attributes
    # (only those that are JSON-friendly)
    for key in ('errno', 'strerror', 'filename', 'filename2'):
        if hasattr(e, key):
            payload[key] = getattr(e, key)

    # If the exception has a kwargs dict (rare), sanitize it
    kwargs = getattr(e, 'kwargs', None)
    if isinstance(kwargs, dict):
        payload['kwargs'] = dict(kwargs)

    return payload


class ReprException(Exception):
    """Wrapper that keeps the original payload if we can’t rebuild it."""
    def __init__(self, payload: dict[str, Any]):
        self.payload = payload
        super().__init__(f'Unable to reconstruct exception from {payload!r}')


def rebuild_exception(payload: dict[str, Any]) -> BaseException:
    """
    Recreate a BaseException from the serialized payload.
    If the payload cannot be used to instantiate the original type,
    we return a lightweight wrapper that stores the payload.
    """
    cls = str_to_class(payload['class'])
    if not cls:
        return ReprException(payload)

    args = tuple(payload.get('args', ()))          # ensures a tuple
    kwargs = dict(payload.get('kwargs', {}))      # ensures a dict

    try:
        return cls(*args, **kwargs)
    except TypeError:
        # Some exceptions, especially library HTTP exceptions, cannot be
        # reconstructed from their constructor args. Fall back gracefully.
        message = payload.get('message')
        if message:
            return Exception(message)
        return ReprException(payload)
    except Exception:
        # Constructor raised an unexpected error – fall back.
        return ReprException(payload)


def get_all_players(
        self,
        linked: bool | None = None,
        watchlist: bool | None = None,
        vip: bool | None = None,
        search: str | None = None,
        present: Iterable[str] | None = None
) -> list[tuple[str, str]]:
    """
    This method `get_all_players` returns a list of tuples containing the UCID and name of players from the database. Filtering can be optionally applied by providing values for the parameters
    * `linked`, `watchlist`, and `vip`.

    :param self: The object instance of the class.
    :param linked: Optional boolean parameter to filter players based on whether they are linked to a Discord account or not. If set to `True`, only linked players will be returned. If set
    * to `False`, only unlinked players will be returned. If not provided, no filtering based on linking status will be applied.
    :param watchlist: Optional boolean parameter to filter players based on whether they are on the watchlist or not. If set to `True`, only players on the watchlist will be returned. If
    * set to `False`, only players not on the watchlist will be returned. If not provided, no filtering based on watchlist status will be applied.
    :param vip: Optional boolean parameter to filter players based on whether they are VIP players or not. If set to `True`, only VIP players will be returned. If set to `False`, only non
    *-VIP players will be returned. If not provided, no filtering based on VIP status will be applied.
    :param search: Optional string parameter to search for players by name or UCID. If provided, only players whose name or UCID contain the search string will be returned.
    :param present: Optional collection of UCIDs the result is BOUND to: only players whose UCID is one of them are returned. It is the WHERE bound a caller that only reaches a SET of servers applies, because ``players`` carries no server column (the players PRESENT on those servers). An empty collection matches nobody; `None` applies no bound at all.
    :return: A list of tuples containing the UCID and name of players from the database.

    """
    clauses = ["length(p.ucid) = 32"]
    params: list[object] = []
    join_watchlist = False
    search_lc = search.lower() if search else None

    if watchlist:
        join_watchlist = True
    elif watchlist is False:
        clauses.append("p.ucid NOT IN (SELECT player_ucid FROM watchlist)")

    if vip:
        clauses.append("p.vip IS NOT FALSE")

    if linked:
        clauses.append("p.discord_id != -1 AND p.manual IS TRUE")
    elif linked is False:
        clauses.append("p.manual IS FALSE")

    if search_lc is not None:
        if is_ucid(search_lc):
            clauses.append("p.ucid = %s")
            params.append(search_lc)
        else:
            clauses.append("(p.name ILIKE %s OR p.ucid ILIKE %s)")
            pattern = f"%{search_lc}%"
            params.extend([pattern, pattern])

    if present is not None:
        # the bound is a WHERE term, never a post-filter: the caller only ever reaches the players
        # PRESENT on the servers it may see. An empty collection is a legal empty array and matches
        # nobody, so a caller with no such server cannot fall back to the unbounded list.
        clauses.append("p.ucid = ANY(%s)")
        params.append(list(present))

    sql = "SELECT p.ucid, p.name FROM players p"
    if join_watchlist:
        sql += " JOIN watchlist w ON p.ucid = w.player_ucid"

    sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY last_seen DESC LIMIT 25"

    with self.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return [(row[0], row[1]) for row in cur.fetchall()]


def is_ucid(ucid: str | None) -> bool:
    """
    :param ucid: The UCID (User Client ID) is a unique identifier used in the system.
    :return: Returns True if the UCID is valid, False otherwise.
    """
    return ucid is not None and len(ucid) == 32 and ucid.isalnum() and ucid == ucid.lower()


def get_presets(node: Node) -> Iterable[str]:
    """
    Return the set of non-hidden presets from the YAML files in the 'config' directory.

    :return: A set of non-hidden presets.
    """
    presets = set()
    for file in Path(node.config_dir).glob('presets*.yaml'):
        with open(file, mode='r', encoding='utf-8') as infile:
            presets |= set([
                name for name, value in new_yaml().load(infile).items()
                if isinstance(value, dict) and not value.get('hidden', False)
            ])
    return presets


def get_preset(node: Node, name: str, filename: str | list[str] | None = None) -> dict | list | None:
    """
    :param node: The node where the configuration is stored.
    :param name: The name of the preset to retrieve.
    :param filename: The optional filename of the preset file to search in. If not provided, it will search for preset files in the 'config' directory.
    :return: The dictionary containing the preset data if found, or None if the preset was not found.
    """
    @cache_with_expiration(120)
    def load_all_presets(filename: Path) -> dict:
        return new_yaml().load(filename.read_text(encoding='utf-8'))

    def _read_presets_from_file(filename: Path, name: str) -> dict | list | None:
        all_presets = load_all_presets(filename)
        preset = all_presets.get(name)
        if isinstance(preset, list):
            return [_read_presets_from_file(filename, x) for x in preset]
        return preset

    if isinstance(filename, str):
        preset_files = [filename]
    elif isinstance(filename, list):
        preset_files = filename
    else:
        preset_files = Path(node.config_dir).glob('presets*.yaml')

    for file in preset_files:
        preset = _read_presets_from_file(Path(file), name)
        if preset:
            return preset
    return None


def is_valid_url(url: str) -> bool:
    """
    Check if a given URL is valid.

    :param url: The URL to be validated.
    :type url: str
    :return: True if the URL is valid, False otherwise.
    :rtype: bool
    """
    try:
        result = urlparse(url)
        return all([result.scheme, result.netloc])
    except ValueError:
        return False


def is_github_repo(url: str) -> bool:
    """
    :param url: The URL of the repository to check.
    :return: True if the URL is a valid GitHub repository URL, False otherwise.

    The `is_github_repo` function takes in a URL and determines whether it is a valid GitHub repository URL. The function returns `True` if the URL is a valid GitHub repository URL, and
    * `False` otherwise.

    To be considered a valid GitHub repository URL, the URL must meet the following criteria:
    - The URL must pass the `is_valid_url` check, which verifies that the URL is valid.
    - The URL must start with 'https://github.com/'.
    - The URL must not end with '.zip'.

    Example Usage:
    ```
    is_github_repo('https://github.com/example/repo')  # True
    is_github_repo('https://github.com/example/repo.zip')  # False
    ```
    """
    return is_valid_url(url) and url.startswith('https://github.com/') and not url.endswith('.zip')


def matches_cron(datetime_obj: datetime, cron_string: str):
    """
    Check if a given datetime object matches the specified cron string.

    :param datetime_obj: The datetime object to be checked.
    :type datetime_obj: datetime.datetime
    :param cron_string: The cron string to be matched against.
    :type cron_string: str
    :return: True if the datetime object matches the cron string, False otherwise.
    :rtype: bool
    """
    cron_job = croniter(cron_string, datetime_obj)
    next_date = cron_job.get_next(datetime)
    prev_date = cron_job.get_prev(datetime)
    return datetime_obj == prev_date or datetime_obj == next_date


def dynamic_import(package_name: str):
    package = importlib.import_module(package_name)
    prefix = package.__name__ + '.'

    # Import every entry the walk yields -- modules as well as packages. Importing only packages
    # made discovery depend on each package's ``__init__`` importing its own service module (the
    # ``@ServiceRegistry.register`` decorator runs on import), so a package that resolves its
    # exports lazily silently unregistered its service.
    for loader, module_name, is_pkg in pkgutil.walk_packages(package.__path__, prefix):
        try:
            importlib.import_module(module_name)
        except Exception as ex:
            logger.error(f"Failed to import {module_name} due to {ex}, skipping.")


def async_cache(func: Callable):
    cache: dict[Any, Any] = {}
    pending: dict[Any, asyncio.Future] = {}
    locks: dict[Any, asyncio.Lock] = {}
    _SENTINEL = object()

    def get_cache_key(*args, **kwargs):
        signature = inspect.signature(func)
        bound_args = signature.bind(*args, **kwargs)
        bound_args.apply_defaults()

        # Convert unhashable types to hashable forms
        hashable_args = []
        for k, v in bound_args.arguments.items():
            if k not in ["interaction"]:  # Removed "self" from the exclusion list
                # For the self-parameter, use its id as part of the key
                if k == "self":
                    hashable_args.append(id(v))
                # if we have a .name element, use this as key instead
                elif hasattr(v, "name") and not isinstance(v, (str, bytes)):
                    hashable_args.append(("name", getattr(v, "name", None)))
                # Convert lists to tuples and handle nested lists
                elif isinstance(v, list):
                    hashable_args.append(tuple(tuple(x) if isinstance(x, list) else x for x in v))
                else:
                    hashable_args.append(v)

        # Use tuple instead of frozenset to preserve order and handle nested structures
        return func.__name__, tuple(hashable_args)

    async def _get_lock(key) -> asyncio.Lock:
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        key = get_cache_key(*args, **kwargs)

        cached = cache.get(key, _SENTINEL)
        if cached is not _SENTINEL:
            return cached

        lock = await _get_lock(key)
        async with lock:
            cached = cache.get(key, _SENTINEL)
            if cached is not _SENTINEL:
                return cached

            fut = pending.get(key)
            if fut is None:
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                pending[key] = fut

                async def run():
                    try:
                        result = await func(*args, **kwargs)
                        cache[key] = result
                        if not fut.done():
                            fut.set_result(result)
                    except Exception as e:
                        if not fut.done():
                            fut.set_exception(e)
                    finally:
                        _ = pending.pop(key, None)

                loop.create_task(run())

        return await fut

    return wrapper


def cache_with_expiration(expiration: int, maxsize: int | None = None):
    """
    Decorator to cache function results for a specific duration.
    Works with both sync and async functions.
    Adds concurrency safety (per-key in-flight coalescing).
    """
    def decorator(func: Callable) -> Callable:
        cache: dict[Any, Any] = {}
        cache_expiry: dict[Any, float] = {}
        pending: dict[Any, asyncio.Future] = {}
        locks: dict[Any, asyncio.Lock] = {}
        signature = inspect.signature(func)
        _SENTINEL = object()

        def get_cache_key(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()                 # keep: positional/kwargs share one key
            key = []
            for k, v in bound.arguments.items():
                if k == "self":
                    key.append(id(v))
                elif hasattr(v, "name") and not isinstance(v, (str, bytes)):
                    key.append(("name", getattr(v, "name", None)))
                elif isinstance(v, list):
                    key.append(tuple(tuple(x) if isinstance(x, list) else x for x in v))
                else:
                    key.append(v)
            return func.__name__, tuple(key)

        def _drop(key):
            cache.pop(key, None); cache_expiry.pop(key, None); locks.pop(key, None)

        def check_cache(cache_key):
            ts = cache_expiry.get(cache_key)
            if ts is None:
                return _SENTINEL
            if time.monotonic() < ts:
                return cache.get(cache_key, _SENTINEL)
            _drop(cache_key)
            return _SENTINEL

        def update_cache(key, result):
            cache[key] = result
            cache_expiry[key] = time.monotonic() + expiration
            while maxsize and len(cache) > maxsize:
                _drop(next(iter(cache)))
            return result

        def cache_clear():
            cache.clear()
            cache_expiry.clear()
            locks.clear()

        async def _get_lock(cache_key) -> asyncio.Lock:
            # Fast path
            lock = locks.get(cache_key)
            if lock is None:
                # Create lazily; a small race is fine (we only need mutual exclusion, not singletons)
                lock = asyncio.Lock()
                locks[cache_key] = lock
            return lock

        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            cache_key = get_cache_key(*args, **kwargs)

            cached_result = check_cache(cache_key)
            if cached_result is not _SENTINEL:
                return cached_result

            lock = await _get_lock(cache_key)
            async with lock:
                cached_result = check_cache(cache_key)
                if cached_result is not _SENTINEL:
                    return cached_result

                fut = pending.get(cache_key)
                if fut is None:
                    loop = asyncio.get_running_loop()
                    fut = loop.create_future()
                    pending[cache_key] = fut

                    async def producer():
                        try:
                            result = await func(*args, **kwargs)
                            update_cache(cache_key, result)
                            if not fut.done():
                                fut.set_result(result)
                        except Exception as e:
                            if not fut.done():
                                fut.set_exception(e)
                        finally:
                            _ = pending.pop(cache_key, None)

                    loop.create_task(producer())

            return await fut

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            cache_key = get_cache_key(*args, **kwargs)

            cached_result = check_cache(cache_key)
            if cached_result is not _SENTINEL:
                return cached_result

            result = func(*args, **kwargs)
            return update_cache(cache_key, result)

        async_wrapper.cache_clear = sync_wrapper.cache_clear = cache_clear
        if inspect.iscoroutinefunction(func):
            return async_wrapper
        return sync_wrapper

    return decorator


def asyncio_run(func: Coroutine[Any, Any, Any]) -> Any:
    if sys.platform == "win32" and sys.version_info >= (3, 14):
        import selectors

        # noinspection PyArgumentList
        return asyncio.run(func, loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
    else:
        return asyncio.run(func)


class ThreadSafeDict(dict):
    def __init__(self, *args, **kwargs):
        self.lock = threading.Lock()
        super(ThreadSafeDict, self).__init__(*args, **kwargs)

    def __getitem__(self, key):
        with self.lock:
            return super(ThreadSafeDict, self).__getitem__(key)

    def __setitem__(self, key, value):
        with self.lock:
            return super(ThreadSafeDict, self).__setitem__(key, value)

    def __delitem__(self, key):
        with self.lock:
            return super(ThreadSafeDict, self).__delitem__(key)

    def __iter__(self):
        with self.lock:
            for key in dict.keys(self):
                yield key, dict.__getitem__(self, key)

    def items(self):
        with self.lock:
            return list(super().items())

    def values(self):
        with self.lock:
            return list(super().values())

    def keys(self):
        with self.lock:
            return list(super().keys())

    def get(self, key, default=None):
        with self.lock:
            return super().get(key, default)

    def pop(self, key, *default):
        with self.lock:
            return super().pop(key, *default)

    def update(self, *args, **kwargs):
        with self.lock:
            return super().update(*args, **kwargs)

    def clear(self):
        with self.lock:
            super().clear()


def _write_temp_file(directory: str, filename: str, data: bytes, identity: tuple | None) -> str:
    """Write *data* to a hidden temp file beside *filename* and return its path.

    The temp file is fsynced, given *identity* (``(mode, uid, gid)``) or a sane default mode when
    *identity* is ``None``, and removed again if anything fails before the caller can replace the
    target with it.
    """
    fd, name = tempfile.mkstemp(dir=directory, prefix='.' + filename + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as outfile:
            outfile.write(data)
            outfile.flush()
            os.fsync(outfile.fileno())
        if identity is not None:
            os.chmod(name, identity[0])
            chown = getattr(os, 'chown', None)
            if chown is not None:
                try:
                    chown(name, identity[1], identity[2])
                except OSError:
                    pass
        else:
            umask = os.umask(0)
            os.umask(umask)
            os.chmod(name, 0o666 & ~umask)
    except BaseException:
        try:
            os.remove(name)
        except OSError:
            pass
        raise
    return name


class SettingsDict(dict):
    """
    A dictionary subclass that represents settings stored in a file.

    :param obj: The DataObject associated with this SettingsDict.
    :type obj: DataObject
    :param path: The path of the settings file.
    :type path: str
    :param root: The root key of the settings file.
    :type root: str
    """
    def __init__(self, obj: DataObject, path: str, root: str):
        super().__init__()
        self.path = path
        self.root = root
        self.mtime = 0
        self.obj = obj
        self.log = obj.log
        self._bus = None
        #: True when the last read fell back to the regex parser instead of the luadata parser.
        self.used_fallback_parser = False
        self.read_file()

    def read_file(self):
        self.used_fallback_parser = False
        if not os.path.exists(self.path):
            return
        self.mtime = os.path.getmtime(self.path)
        data = None
        if self.path.lower().endswith('.lua'):
            try:
                last_error = None
                for i in range(0, 3):
                    try:
                        data = luadata.read(self.path, encoding='utf-8')
                        break
                    except LuaSyntaxError as ex:
                        last_error = ex
                        time.sleep(0.5)
                else:
                    raise last_error
            except Exception as ex:
                self.log.debug(f"Exception while reading {self.path}:\n{ex}")
                try:
                    data = alternate_parse_settings(self.path)
                except Exception:
                    data = None
                if data:
                    self.used_fallback_parser = True
                else:
                    data = self._restore_backup()
                    if data is None:
                        self.log.error("- Error while parsing {}:\n{}".format(os.path.basename(self.path), ex))
                        raise ex
        elif self.path.lower().endswith('.yaml'):
            with open(self.path, mode='r', encoding='utf-8') as file:
                data = new_yaml().load(file)
        if data:
            self.clear()
            self.update(data)

    def _restore_backup(self):
        """Restore a clean ``.bak`` over an unparseable file; return its data, or ``None``."""
        backup_path = self.path + '.bak'
        if not os.path.exists(backup_path):
            return None
        try:
            with open(backup_path, 'rb') as infile:
                content = infile.read()
            data = luadata.read(backup_path, encoding='utf-8')
        except Exception as ex:
            self.log.warning(f"- Could not restore {self.path} from {backup_path}: {ex}")
            return None
        if not data:
            return None
        corrupt_path = self.path + '.corrupt'
        suffix = 1
        while os.path.exists(corrupt_path):
            corrupt_path = f"{self.path}.corrupt.{suffix}"
            suffix += 1
        try:
            st = os.stat(self.path)
            identity = (st.st_mode & 0o7777, st.st_uid, st.st_gid)
        except OSError:
            identity = None
        tmp_name = None
        try:
            tmp_name = _write_temp_file(os.path.dirname(os.path.abspath(self.path)),
                                        os.path.basename(self.path), content, identity)
            os.replace(self.path, corrupt_path)
            os.replace(tmp_name, self.path)
            tmp_name = None
        except Exception as ex:
            self.log.warning(f"- Could not restore {self.path} from {backup_path}: {ex}")
            if not os.path.exists(self.path) and os.path.exists(corrupt_path):
                os.replace(corrupt_path, self.path)
            return None
        finally:
            if tmp_name:
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass
        self.mtime = os.path.getmtime(self.path)
        self.log.warning(
            f"- {os.path.basename(self.path)} could not be parsed and was restored from "
            f"{os.path.basename(backup_path)}; the broken file was kept as "
            f"{os.path.basename(corrupt_path)}.")
        return data

    def write_file(self):
        # DO NOT write empty config files. This means in general that there is an error.
        if not len(self):
            self.log.error("- Writing of {} aborted due to empty set.".format(os.path.basename(self.path)))
            return
        target = os.path.abspath(self.path)
        directory = os.path.dirname(target) or os.curdir
        filename = os.path.basename(target)
        is_lua = self.path.lower().endswith('.lua')
        is_yaml = self.path.lower().endswith('.yaml')

        try:
            st = os.stat(target)
            identity = (st.st_mode & 0o7777, st.st_uid, st.st_gid)
        except FileNotFoundError:
            identity = None

        def serialize():
            if is_lua:
                return (f"{self.root} = " + luadata.serialize(
                    self, indent='\t', indent_level=0)).encode('utf-8')
            if is_yaml:
                import io
                buffer = io.StringIO()
                new_yaml().dump(dict(self), buffer)
                return buffer.getvalue().encode('utf-8')
            return b''

        def write_temp(data):
            return _write_temp_file(directory, filename, data, identity)

        data = serialize()
        try:
            with open(target, 'rb') as infile:
                current = infile.read()
        except FileNotFoundError:
            current = None
        if current == data:
            return

        tmp_name = None
        bak_tmp = None
        try:
            tmp_name = write_temp(data)
            if identity is not None:
                with open(target, 'rb') as infile:
                    previous = infile.read()
                if previous:
                    bak_tmp = write_temp(previous)
                    os.replace(bak_tmp, target + '.bak')
                    bak_tmp = None
            if not os.path.exists(target):
                self.log.info(f"- Creating {self.path} as it did not exist yet.")
            os.replace(tmp_name, target)
            tmp_name = None
            self.mtime = os.path.getmtime(target)
        finally:
            for leftover in (tmp_name, bak_tmp):
                if leftover:
                    try:
                        os.remove(leftover)
                    except OSError:
                        pass

    @property
    def bus(self) -> "ServiceBus":
        if self._bus is None:
            from core.services.registry import ServiceRegistry
            from services.servicebus import ServiceBus

            self._bus = ServiceRegistry.get(ServiceBus)
        return self._bus

    def update_master(self, key, value = None, *, method: str):
        if self.root == 'cfg':
            obj = '_settings'
        else:
            obj = '_options'
        params = {
            "key": key,
            "sync": False
        }
        if value:
            params['value'] = value
        msg = {
            "command": "rpc",
            "object": "Server",
            "server_name": self.obj.name,
            "method": f"{obj}.{method}",
            "params": {
                "key": key,
                "value": value,
                "sync": False
            }
        }
        if self.bus:
            self.bus.loop.create_task(self.bus.send_to_node(msg))

    def __setitem__(self, key, value, *, sync: bool = False):
        if os.path.exists(self.path) and self.mtime < os.path.getmtime(self.path):
            self.log.debug(f'{self.path} changed, re-reading from disk.')
            self.read_file()
        super().__setitem__(key, value)
        self.write_file()
        if not self.obj.node.master:
            self.update_master(key, value, method='__setitem__')

    def set_cached(self, key, value, *, sync: bool = False):
        """Assign *key* in the cache without writing the settings file."""
        if os.path.exists(self.path) and self.mtime < os.path.getmtime(self.path):
            self.log.debug(f'{self.path} changed, re-reading from disk.')
            self.read_file()
        super().__setitem__(key, value)
        if not self.obj.node.master:
            self.update_master(key, value, method='set_cached')

    def __getitem__(self, item):
        if os.path.exists(self.path) and self.mtime < os.path.getmtime(self.path):
            self.log.debug(f'{self.path} changed, re-reading from disk.')
            self.read_file()
        return super().__getitem__(item)

    def __delitem__(self, key, *, sync: bool = False):
        if os.path.exists(self.path) and self.mtime < os.path.getmtime(self.path):
            self.log.debug(f'{self.path} changed, re-reading from disk.')
            self.read_file()
        if self.get(key) is not None:
            super().__delitem__(key)
            self.write_file()
            if not self.obj.node.master:
                self.update_master(key, method='__delitem__')

    def get(self, key, default=None):
        try:
            return self.__getitem__(key)
        except KeyError:
            return default

    def pop(self, key, *default):
        try:
            value = self.__getitem__(key)
            self.__delitem__(key)
        except KeyError:
            if default:
                return default[0]
            else:
                raise
        return value


class RemoteSettingsDict(dict):
    """A dictionary-like class for managing remote settings.

    This class inherits from the built-in dict class and provides additional functionality for managing settings on a remote server.

    Args:
        server (ServerProxy): The server proxy object that handles communication with the remote server.
        obj (str): The name of the object on the remote server that the settings belong to.
        data (dict | None): Optional initial data for the settings dictionary.

    Attributes:
        server (ServerProxy): The server proxy object that handles communication with the remote server.
        obj (str): The name of the object on the remote server that the settings belong to.

    """
    def __init__(self, server: ServerProxy, obj: str, data: dict | None = None):
        from core.services.registry import ServiceRegistry
        from services.servicebus import ServiceBus

        self.server = server
        self.obj = obj
        self.bus = ServiceRegistry.get(ServiceBus)
        if data:
            super().__init__(data)

    def __setitem__(self, key, value, *, sync: bool = True):
        super().__setitem__(key, value)
        if sync:
            msg = {
                "command": "rpc",
                "object": "Server",
                "server_name": self.server.name,
                "method": f"{self.obj}.__setitem__",
                "params": {
                    "key": key,
                    "value": value
                }
            }
            self.bus.loop.create_task(self.bus.send_to_node(msg, node=self.server.node))

    def __delitem__(self, key, *, sync: bool = True):
        super().__delitem__(key)
        if sync:
            msg = {
                "command": "rpc",
                "object": "Server",
                "server_name": self.server.name,
                "method": f"{self.obj}.__delitem__",
                "params": {
                    "key": key
                }
            }
            self.bus.loop.create_task(self.bus.send_to_node(msg, node=self.server.node))

    def set_cached(self, key, value, *, sync: bool = False):
        """Assign *key* in the cache. The RPC receiver already holds the value, so it never echoes
        it back; *sync* True forwards the value to the owning node, whose own cache then answers."""
        super().__setitem__(key, value)
        if sync:
            msg = {
                "command": "rpc",
                "object": "Server",
                "server_name": self.server.name,
                "method": f"{self.obj}.set_cached",
                "params": {
                    "key": key,
                    "value": value,
                    "sync": False
                }
            }
            self.bus.loop.create_task(self.bus.send_to_node(msg, node=self.server.node))


def tree_delete(d: dict, key: str, debug: bool | None = False):
    """
    Clears an element from nested structure (a mix of dictionaries and lists)
    given a key in the form "root/element1/element2".
    """
    keys = key.split('/')
    curr_element = d

    try:
        for key in keys[:-1]:
            if isinstance(curr_element, dict):
                curr_element = curr_element[key]
            else:  # if it is a list
                curr_element = curr_element[int(key)]
    except KeyError:
        return

    if debug:
        logger.debug("  " * len(keys) + f"|_ Deleting {keys[-1]}")

    if isinstance(curr_element, dict):
        if isinstance(curr_element[keys[-1]], dict):
            curr_element[keys[-1]] = {}
        elif isinstance(curr_element[keys[-1]], list):
            curr_element[keys[-1]] = []
        else:
            del curr_element[keys[-1]]
    else:  # if it's a list
        curr_element.pop(int(keys[-1]))


def deep_merge(d1: Mapping[str, Any], d2: Mapping[str, Any]) -> Mapping[str, Any]:
    """
       Merge two dictionaries recursively.  Non‑mapping values are overwritten.

       Parameters
       ----------
       d1, d2 : Mapping
           Input mappings to merge.  They are *not* modified.

       Returns
       -------
       dict
           A new Mapping containing the deep merge of `d1` and `d2`.
       """
    if not isinstance(d1, Mapping):
        raise TypeError(f"d1 must be a Mapping, got {type(d1).__name__}")
    if not isinstance(d2, Mapping):
        raise TypeError(f"d2 must be a Mapping, got {type(d2).__name__}")

    result: dict = dict(d1)  # shallow copy of d1

    for key, value in d2.items():
        # If both sides are mappings, merge recursively
        if (
                key in result
                and isinstance(result[key], Mapping)
                and isinstance(value, Mapping)
        ):
            result[key] = deep_merge(result[key], value)
        else:
            # Overwrite or add the new key/value pair
            result[key] = value

    return result


def update_in_place(d1: dict, d2: dict) -> dict:
    """
    Update *d1* in place, replacing values with those from *d2*
    only for keys that already exist in *d1*.

    Keys that appear only in *d2* are ignored; keys that appear only in *d1*
    retain their original values.

    Parameters
    ----------
    d1 : dict
        The dictionary to be updated.
    d2 : dict
        The source of replacement values.

    Returns
    -------
    dict
        The updated dictionary *d1*.
    """

    for k, v1 in d1.items():
        if k in d2:
            v2 = d2[k]
            if isinstance(v1, dict) and isinstance(v2, dict):
                update_in_place(v1, v2)
            else:
                d1[k] = v2
    return d1


def hash_password(password: str) -> str:
    # Generate an 11-character alphanumeric string
    key = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(11))

    # Create a 32-byte-digest using the "Blake2b" hash algorithm
    # with the password as the input and the key as the key
    password_bytes = password.encode('utf-8')
    key_bytes = key.encode('utf-8')
    digest = hashlib.blake2b(password_bytes, key=key_bytes, digest_size=32).digest()

    # Base64URL encode the resulting 32 byte digest
    encoded_digest = base64.urlsafe_b64encode(digest).replace(b'=', b'').decode()

    # Create a string with the salt and the Base64URL encoded digest separated by a ":"
    hashed_password = key + ':' + encoded_digest

    return hashed_password


async def run_parallel_nofail(*tasks):
    """Run tasks in parallel, ignoring any failures."""
    await asyncio.gather(*tasks, return_exceptions=True)


def safe_set_result(fut: asyncio.Future, payload: dict) -> None:
    if not fut.done():
        fut.set_result(payload)


def evaluate(value: str | int | float | bool | list | dict, **kwargs) -> str | int | float | bool | list | dict:
    """
    Evaluate the given value, replacing placeholders with keyword arguments if necessary.

    :param value: The value to evaluate. Can be a string, integer, float, or boolean.
    :param kwargs: Additional keyword arguments to replace placeholders in the value.
    :return: The evaluated value. Returns the input value if it is not a string or if it does not start with '$'.
             If the input value is a string starting with '$', it will be evaluated with placeholders replaced by keyword arguments.
    """
    def _evaluate(value, **kwargs):
        import random
        import math

        if isinstance(value, (int, float, bool)) or not value.startswith('$'):
            return value
        value = format_string(value[1:], **kwargs)
        namespace = {k: v for k, v in globals().items() if not k.startswith("__")}
        namespace |= {
            'random': random,
            'math': math
        }
        try:
            return eval(value, namespace, kwargs) if value else False
        except Exception:
            logger.error(f"Error evaluating: {value} using kwargs={repr(kwargs)}")
            raise

    if isinstance(value, list):
        for i in range(len(value)):
            value[i] = _evaluate(value[i], **kwargs)
        return value
    elif isinstance(value, dict):
        return {_evaluate(k, **kwargs): evaluate(v, **kwargs) for k, v in value.items()}
    else:
        return _evaluate(value, **kwargs)


def for_each(data: dict, search: list[str], depth: int | None = 0, *,
             debug: bool | None = False, **kwargs) -> Generator[dict | None]:
    """
    :param data: The data to iterate over.
    :param search: The search pattern to match elements in the data.
    :param depth: The current depth of the recursion. (Optional, default=0)
    :param debug: Flag indicating whether to print debug information. (Optional, default=False)
    :param kwargs: Additional keyword arguments for evaluating search patterns.
    :return: A generator that yields matching elements found in the data.

    This method recursively searches for elements in the given data that match the search pattern. The search pattern is defined as a list of strings, where each string represents a step
    * in the search process. Each element in the data will be evaluated against the search pattern, and if a match is found, it will be yielded by the generator.

    The method supports various search patterns:
    - "*" indicates iterating over elements in a list or dictionary.
    - "[index1, index2, ...]" indicates selecting specific indexes in a list or dictionary.
    - "$expression" indicates evaluating a search pattern with additional keyword arguments.

    If the search pattern is fully matched or the data is empty, the method will yield the data itself. If debug is set to True, debug information will be printed during the search process
    *.
    """
    def process_iteration(_next, data, search, depth, debug, **kwargs):
        if isinstance(data, list):
            for value in data:
                yield from for_each(value, search, depth + 1, debug=debug, **kwargs)
        elif isinstance(data, dict):
            for value in data.values():
                yield from for_each(value, search, depth + 1, debug=debug, **kwargs)

    def process_indexing(_next, data, search, depth, debug, **kwargs):
        if isinstance(data, list):
            indexes = [int(x.strip()) for x in _next[1:-1].split(',')]
            for index in indexes:
                if index <= 0 or len(data) < index:
                    if debug:
                        logger.debug("  " * depth + f"|_ {index}. element not found")
                    yield None
                if debug:
                    logger.debug("  " * depth + f"|_ Selecting {index}. element")
                yield from for_each(data[index - 1], search, depth + 1, debug=debug, **kwargs)
        elif isinstance(data, dict):
            indexes = [x.strip() for x in _next[1:-1].split(',')]
            for index in indexes:
                if index not in data:
                    if debug:
                        logger.debug("  " * depth + f"|_ {index}. element not found")
                    yield None
                if debug:
                    logger.debug("  " * depth + f"|_ Selecting element {index}")
                yield from for_each(data[index], search, depth + 1, debug=debug, **kwargs)

    def process_pattern(_next, data, search, depth, debug, **kwargs):
        if isinstance(data, list):
            for idx, value in enumerate(data):
                if evaluate(_next, **(kwargs | value)):
                    if debug:
                        logger.debug("  " * depth + f"  - Element {idx + 1} matches.")
                    yield from for_each(value, search, depth + 1, debug=debug, **kwargs)
        elif isinstance(data, dict):
            if any(x for x in data.keys() if isinstance(x, int)):
                for idx, value in data.items():
                    if evaluate(_next, **(kwargs | value)):
                        if debug:
                            logger.debug("  " * depth + f"  - Element {idx} matches.")
                        yield from for_each(value, search, depth + 1, debug=debug, **kwargs)
            elif evaluate(_next, **(kwargs | data)):
                if debug:
                    logger.debug("  " * depth + f"  - Element {format_string(_next[1:], **kwargs)} matches.")
                yield from for_each(data, search, depth + 1, debug=debug, **kwargs)

    if not data or len(search) == depth:
        if len(search) == depth:
            if debug:
                logger.debug("  " * depth + "|_ RESULT found => Processing ...")
            yield data
        else:
            logger.debug("  " * depth +  "|_ NO result found, skipping.")
            yield None
    else:
        _next = search[depth]
        if _next == '*':
            if debug:
                logger.debug("  " * depth + f"|_ Iterating over {len(data)} {search[depth - 1]} elements")
            yield from process_iteration(_next, data, search, depth, debug, **kwargs)
        elif _next.startswith('['):
            yield from process_indexing(_next, data, search, depth, debug, **kwargs)
        elif _next.startswith('$'):
            if debug:
                pattern = format_string(_next[1:], **kwargs)
                logger.debug("  " * depth + f"|_ Searching pattern {pattern} on {len(data)} {search[depth - 1]} elements")
            yield from process_pattern(_next, data, search, depth, debug, **kwargs)
        elif _next in data:
            if debug:
                logger.debug("  " * depth + f"|_ {_next} found.")
            yield from for_each(data.get(_next), search, depth + 1, debug=debug, **kwargs)
        else:
            if debug:
                logger.debug("  " * depth + f"|_ {_next} not found.")
            yield None


class YAMLError(Exception):
    """

    The `YAMLError` class is an exception class raised when there is an error encountered while parsing or scanning a YAML file.

    **Methods:**

    """
    def __init__(self, file: str, ex: MarkedYAMLError | ValueError | SchemaError):
        super().__init__(f"Error in {file}, " + ex.__str__().replace('"<unicode string>"', file))


class DictWrapper:
    """A wrapper for dictionaries enabling both attribute and key-based access."""

    def __init__(self, data, return_none: bool = False):
        """Initialize with a dictionary or a list."""
        if isinstance(data, dict):
            self._data = {k: self._wrap(v) for k, v in data.items()}
        elif isinstance(data, list):
            self._data = [self._wrap(v) for v in data]
        else:
            self._data = data  # Handle non-dict types (e.g., primitive values)
        self.return_none = return_none

    @staticmethod
    def _wrap(value):
        """Wrap nested dictionaries or lists inside DictWrapper."""
        if isinstance(value, dict):
            return DictWrapper(value)
        elif isinstance(value, list):
            return [DictWrapper._wrap(v) for v in value]
        return value

    def __getattr__(self, name):
        """Access dictionary keys as attributes."""
        try:
            return self._data[name]
        except KeyError:
            if self.return_null:
                return None
            raise AttributeError(f"Attribute '{name}' not found")

    def __setattr__(self, name, value):
        """Set dictionary keys as attributes."""
        if name == "_data":
            super().__setattr__(name, value)
        else:
            self._data[name] = self._wrap(value)

    def __delattr__(self, name):
        """Delete keys like attributes."""
        try:
            del self._data[name]
        except KeyError:
            raise AttributeError(f"Attribute '{name}' not found")

    def __getitem__(self, key):
        """Support list-style or dictionary-style key/item access."""
        return self._data[key]

    def __setitem__(self, key, value):
        """Set items using key."""
        self._data[key] = self._wrap(value)

    def __delitem__(self, key):
        """Support item deletion."""
        del self._data[key]

    def __iter__(self):
        """Allow iteration."""
        return iter(self._data)

    def __repr__(self):
        """Pretty representation."""
        return repr(self._data)

    def to_dict(self):
        def _unwrap_list(value):
            if isinstance(value, list):
                return [(v.to_dict() if isinstance(v, DictWrapper) else _unwrap_list(v)) for v in value]
            return value

        if isinstance(self._data, dict):
            return {
                k: (v.to_dict() if isinstance(v, DictWrapper) else _unwrap_list(v)) for k, v in self._data.items()
            }
        elif isinstance(self._data, list):
            return _unwrap_list(self._data)
        return self._data

    def clone(self):
        """Deeply clone the DictWrapper object."""
        return DictWrapper(deepcopy(self.to_dict()))


def default_serializer(obj):
    if isinstance(obj, Port):
        return repr(obj)
    return str(obj)


def format_dict_pretty(d: dict) -> str:
    """Convert dictionary to pretty-printed JSON string with indentation."""

    # Convert to string keys and sort manually
    items = sorted(d.items(), key=lambda x: str(x[0]))
    sorted_dict = dict(items)

    return json.dumps(sorted_dict, indent=4, sort_keys=False, default=default_serializer)


def show_dict_diff(old_dict: dict[str, Any], new_dict: dict[str, Any], context_lines: int = 3) -> str:
    """
    Generate a Discord-friendly diff between two dictionaries with context lines.

    Args:
        old_dict: Original dictionary
        new_dict: Modified dictionary
        context_lines: Number of context lines to show before and after changes

    Returns:
        String formatted for Discord with diff syntax highlighting
    """
    # Convert both dictionaries to a pretty-printed format
    old_str = format_dict_pretty(old_dict).splitlines()
    new_str = format_dict_pretty(new_dict).splitlines()

    # Generate a unified diff with specified context
    diff = list(unified_diff(old_str, new_str, lineterm='', n=context_lines))

    # Build the formatted string for Discord
    result = ["```diff"]
    for line in diff:
        # Skip the header lines that show file names
        if line.startswith('---') or line.startswith('+++'):
            continue
        result.append(line)
    result.append("```")

    return '\n'.join(result)


def to_valid_pyfunc_name(raw_name: str) -> str:
    """
    Convert an arbitrary name (e.g. 'test-1') into a legal Python identifier.

    Rules applied (in order):

    1. Replace every character that is **not** `[A-Za-z0-9_]` with an underscore.
    2. If the resulting string starts with a digit, prepend an underscore.
    3. If the result is a Python keyword (`def`, `class`, …), prefix it with an underscore as well.

    The function returns the sanitized name; the original name is kept unchanged.
    """
    # 1️⃣  Replace everything that is not a word character
    cleaned = re.sub(r'\W', '_', raw_name)

    # 2️⃣  If it starts with a digit, add a leading underscore
    if re.match(r'^\d', cleaned):
        cleaned = '_' + cleaned

    # 3️⃣  Avoid Python keywords
    if keyword.iskeyword(cleaned):
        cleaned = '_' + cleaned

    return cleaned


# -------------------------------------------------------------
# 1️⃣  Unit → seconds mapping (only integer units allowed)
# -------------------------------------------------------------
_UNIT_TO_SECONDS = {
    # days
    "day": 24 * 3600,
    "days": 24 * 3600,
    "d": 24 * 3600,
    # weeks
    "week": 7 * 24 * 3600,
    "weeks": 7 * 24 * 3600,
    "w": 7 * 24 * 3600,
    # months → 30 days (approx)
    "month": 30 * 24 * 3600,
    "months": 30 * 24 * 3600,
    "mon": 30 * 24 * 3600,
    # years → 365 days (approx)
    "year": 365 * 24 * 3600,
    "years": 365 * 24 * 3600,
    # hours
    "hour": 3600,
    "hours": 3600,
    "h": 3600,
    "hrs": 3600,
    # minutes
    "minute": 60,
    "minutes": 60,
    "min": 60,
    "mins": 60,
    # seconds (no fractions allowed)
    "second": 1,
    "seconds": 1,
    "sec": 1,
    "secs": 1,
}

# -------------------------------------------------------------
# 2️⃣  Regex: captures "number + unit" pairs
# -------------------------------------------------------------
#   - number must be an integer (optional sign, no decimal point)
#   - unit must be one of the keys in _UNIT_TO_SECONDS
_INTERVAL_RE = re.compile(r'([+-]?\d+)\s*(\w+)', re.IGNORECASE)


def _is_valid_unit(unit: str) -> bool:
    return unit.lower() in _UNIT_TO_SECONDS


def pg_interval_to_seconds(interval: str) -> int:
    """
    Convert a PostgreSQL‑style interval literal to whole seconds.

    Rules
    -----
    * Only integer values are accepted for all units.
      If a value contains a decimal point, a ValueError is raised.
    * Units below “seconds” (milliseconds, microseconds, …) are rejected.
    * The function returns an *integer* number of seconds (no fractional part).

    Parameters
    ----------
    interval : str
        Example: "1 day 2 hours", "3 weeks", "-2 days 15 minutes 30 seconds"

    Returns
    -------
    int
        Total number of seconds.

    Raises
    ------
    ValueError
        If the string contains a fractional value, an unknown unit, or
        a sub‑second unit.
    """
    total_seconds = 0

    # Scan the string for all "number unit" pairs
    for num_str, unit in _INTERVAL_RE.findall(interval):
        # 1️⃣  Unit check
        if not _is_valid_unit(unit):
            raise ValueError(f"Unsupported or sub‑second unit: '{unit}'")

        # 2️⃣  Value check – must be an integer
        #      (num_str comes from the regex that only accepts plain integers)
        #      The regex already guarantees no decimal point,
        #      so we can safely convert to int.
        try:
            value = int(num_str)
        except ValueError:  # pragma: no cover – defensive
            raise ValueError(f"Invalid number: {num_str!r}")

        # 3️⃣  Convert to seconds and accumulate
        total_seconds += value * _UNIT_TO_SECONDS[unit.lower()]

    return total_seconds


async def get_latest_postgres_version(node: Node, version: str | None = None) -> dict | None:
    ssl_ctx = ssl.create_default_context(cafile=certifi.where())

    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=ssl_ctx)
        ) as session:
            async with session.get(
                "https://www.postgresql.org/versions.json",
                proxy=node.proxy,
                proxy_auth=node.proxy_auth,
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(encoding="utf-8")

        # if we did not pass a version, return the latest available
        if not version:
            return data[-1]

        my_version = parse(version)
        check = next((x for x in data if x['major'] == str(my_version.major)), None)
        if not check:
            return None
        return check
    except Exception:
        return None


async def get_latest_python_version(node: Node, version: str | None = None) -> dict | None:
    ssl_ctx = ssl.create_default_context(cafile=certifi.where())

    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=ssl_ctx)
        ) as session:
            async with session.get(
                "https://endoflife.date/api/v1/products/python",
                proxy=node.proxy,
                proxy_auth=node.proxy_auth,
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(encoding="utf-8")

        releases = data.get('result', {}).get('releases', [])
        if not releases:
            return None

        # if we did not pass a version, return the latest available
        if not version:
            return releases[0]

        my_version = parse(version)
        check = next((x for x in releases if x['name'] == f"{my_version.major}.{my_version.minor}"), None)
        if not check:
            return None
        return check
    except Exception:
        return None


def _release(version: str, parts: int = 3) -> tuple[int, ...] | None:
    """The first *parts* numbers of a version, zero-padded, or ``None`` when it cannot be read."""
    try:
        numbers = list(parse(version).release[:parts])
    except (InvalidVersion, TypeError):
        return None
    return tuple(numbers + [0] * (parts - len(numbers)))


def is_major_version_change(installed: str, latest: str) -> bool:
    """Whether *latest* is a major step up from *installed* — one of the first three numbers moved.

    A release that only moves the fourth number is a hotfix and may be applied unattended; a change in the third one
    is a feature release, and the installer and migrations behind it belong to an operator. An unreadable version is
    NOT major on purpose: a format this does not understand must never switch every future update off.
    """
    current, available = _release(installed), _release(latest)
    if current is None or available is None:
        return False
    return current != available


def upgrade_message(installed: str | None = None, latest: str | None = None) -> str:
    """The ONE wording for "a DCSServerBot update is waiting for a human".

    With both versions it says what is waiting and why it was not applied; without them it is the sentence the
    path without autoupdate has always logged.
    """
    if installed and latest:
        return (f"New update for DCSServerBot available: {installed} -> {latest}.\n"
                f"This is a major version, so it is not applied automatically.\n"
                f"Use /node upgrade or update.cmd to apply it.")
    return "New update for DCSServerBot available!\nUse /node upgrade or enable autoupdate to apply it."


DRIVE_REMOTE = 4


def is_remote_path(path: str) -> tuple[bool, str]:
    """``(is_remote, resolved)`` for *path*, resolving junctions and symlinks first.

    ``resolved`` is ``os.path.realpath(path)``. On Windows that goes through
    ``GetFinalPathNameByHandleW``, so a local directory that reparse-points into a share comes back
    as its ``\\\\server\\share\\...`` target and a path that only *looks* local is classified correctly.

    Remote means: a UNC path, a mapped network drive, or a local reparse point resolving to either.
    An unresolvable path (share offline, a component this account cannot traverse) is returned
    unchanged and reported **local** — the call never raises, so a caller may classify at startup.
    """
    resolved = os.path.realpath(path)
    if resolved.startswith(('\\\\', '//')):
        return True, resolved
    if sys.platform == 'win32':
        drive = os.path.splitdrive(os.path.abspath(resolved))[0]
        if drive and ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(drive + '\\')) == DRIVE_REMOTE:
            return True, resolved
    return False, resolved
