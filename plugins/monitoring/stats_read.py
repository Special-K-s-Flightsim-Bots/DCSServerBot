"""The ONE definition of the statistics numbers: the server reads and the node read.

Every function here answers PLAIN ROWS (dicts) from one statement and formats nothing — no embed
text, no labels, no column renaming. The Discord report elements (``serverstats.py``,
``admin/reports.py``) and the console's actions (``monitoring/actions.py``) both call them, so a
second copy of a statement cannot exist and the two surfaces cannot disagree about a number.

``period_clause`` is the SQL fragment the bot's OWN period filter produced
(``StatisticsFilter.filter``), interpolated into the statement the way the report has always
interpolated it; ``period_clause()`` below is the one place a period NAME is turned into one.

The per-player first-visit fact (``MIN(hop_on)`` per player and server) is read from
``mv_player_first_seen``, rebuilt by userstats' hourly refresh; every answer that depends on it is
as fresh as that refresh, never live.
"""
from __future__ import annotations

import logging
import re
import types
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from psycopg.rows import dict_row

log = logging.getLogger(__name__)

#: The row limits the ``serverstats.json`` report declares for its two TOP tables, so the console's
#: default view is the report's default view.
SERVER_STATS_MISSION_LIMIT = 3
SERVER_STATS_MODULE_LIMIT = 10

#: The periods ``/node statistics`` publishes (its command's ``Literal``), lower-cased. Anything
#: else is :data:`NODE_STATS_DEFAULT_PERIOD`, which is that command's own default.
NODE_STATS_PERIODS: tuple[str, ...] = ("hour", "day", "week", "month")
NODE_STATS_DEFAULT_PERIOD = "hour"

#: The window (in days) each period name covers, for the series that derive their bounds from the
#: filtered rows on their own day count. ``all`` keeps :data:`DEFAULT_WINDOW_DAYS`.
DEFAULT_WINDOW_DAYS = 30

#: The window = the report's own default whenever a period name cannot be expressed as one.
_PERIOD_DAYS: dict[str, int] = {
    "today": 1,
    "yesterday": 1,
    "day": 1,
    "week": 7,
    "month": 30,
    "quarter": 90,
    "halfyear": 182,
    "year": 365,
}

#: The trailing ``N unit`` form a custom ``start-end`` selection may use as its end side.
_TRAILING_PERIOD = re.compile(r'^\d+\s+(year|month|week|day|hour|minute|quarter|halfyear)s?$')

#: The closed range an explicit ``window_days`` argument is accepted in, in days.
MIN_WINDOW_DAYS = 1
MAX_WINDOW_DAYS = 365

#: Above this many days a per-day series stops being readable as a column chart, so the unique-user
#: series is read at WEEK grain instead — the counts are still distinct per bucket, never a sum of
#: the daily ones.
UNIQUE_USERS_WEEKLY_AFTER_DAYS = 90

#: The days-present bin ladder of ``user_engagement``: ``(largest span the width covers, bin width)``
#: in days. Up to 31 days every day is its own bin, up to 180 days the bins are weekly, and a longer
#: window is binned by 30 days.
ENGAGEMENT_BIN_LADDER: tuple[tuple[int | None, int], ...] = ((31, 1), (180, 7), (None, 30))


def _where(server_name: str | None) -> str:
    """The server restriction a read carries, or an empty string for the whole installation."""
    return "AND m.server_name = %(server_name)s" if server_name else ""


def _mv_where(server_name: str | None) -> str:
    """The server restriction on ``mv_player_first_seen``, whose column is ``server_name``."""
    return "WHERE server_name = %(server_name)s" if server_name else ""


def _limit(limit: int) -> int:
    """A row limit as an integer — the one value these statements interpolate besides the clause.

    A limit reaches a statement as text, so it is forced through ``int`` here rather than trusted:
    a caller-supplied string would otherwise be spliced into the SQL.
    """
    return int(limit)


async def _rows(pool: Any, statement: str, params: dict) -> list[dict]:
    """Every row of *statement* as a plain dict, in the order the statement returns them."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(statement, params)
            return [dict(row) async for row in cursor]


def period_clause(period: str | None, node: Any = None) -> tuple[str, str]:
    """The SQL clause for a public period name, and the name it resolved to.

    ``PeriodFilter`` is the bot's one definition of a period, so its vocabulary is the only one
    accepted: a name it does not publish is ``all`` — the value the report's own period filter
    defaults to (``PeriodFilter()`` with no period), i.e. no restriction at all.
    """
    from plugins.userstats.filter import PeriodFilter, StatisticsFilter

    wanted = (period or "").strip().lower()
    if wanted not in PeriodFilter.list(node):
        wanted = "all"
    try:
        # ``detect`` expects a bot: an object carrying the ``node`` the filters read their pools from.
        detected = StatisticsFilter.detect(cast(Any, types.SimpleNamespace(node=node)), wanted)
    except Exception:
        log.warning("statistics: the period filter could not be detected, using '%s'", wanted)
        detected = None
    if type(detected) is not PeriodFilter or detected.period != wanted:
        detected = PeriodFilter(wanted)
    return detected.filter(node), wanted


def period_days(period: str) -> int:
    """The day count a resolved period name covers, for the reads declared on a window.

    ``all`` states no interval of its own, so it keeps :data:`DEFAULT_WINDOW_DAYS`.
    """
    return _PERIOD_DAYS.get((period or "").strip().lower(), DEFAULT_WINDOW_DAYS)


def unique_users_grain(period: str | None) -> str:
    """The bucket a span series is read at for *period*: ``week`` once a range is long.

    ``all`` — and ``None``, whose filter is ``1 = 1`` — is the whole history and is bucketed by
    week for that reason alone; every other name answers by its own day count, so the switch is
    :data:`UNIQUE_USERS_WEEKLY_AFTER_DAYS` and nothing else.
    """
    name = (period or "").strip().lower()
    if name in ("", "all"):
        return "week"
    return "week" if period_days(name) > UNIQUE_USERS_WEEKLY_AFTER_DAYS else "day"


def mission_time_clause(stat_filter: Any) -> str | None:
    """The ``serverstats.time`` window a ``StatisticsFilter`` selects, or ``None`` when it has none.

    ``serverstats`` has no ``hop_on``/``hop_off`` pair and no player dimension, so each filter
    family is translated onto its own columns: ``PeriodFilter`` named durations become the trailing
    interval, ``today``/``yesterday`` the calendar day, and a custom ``start-end`` selection the
    same span semantics expressed on ``time``; ``None``/``all`` is ``1 = 1``. A campaign is bounded
    by its ``campaigns`` tsrange (a NULL stop is open-ended), a mission by the ``mission_id`` of the
    missions whose name matches. A squadron cannot be expressed at all and answers ``None`` so the
    caller draws an empty state instead of a wrong window.
    """
    from core import utils
    from plugins.userstats.filter import CampaignFilter, MissionFilter, PeriodFilter, SquadronFilter

    if isinstance(stat_filter, SquadronFilter):
        return None
    if isinstance(stat_filter, CampaignFilter):
        name = stat_filter.period
        name = name[9:].strip() if name and name.startswith('campaign:') else name
        sanitised = utils.sanitize_string(name or '')
        return (f"time <@ (SELECT tsrange(start, stop) FROM campaigns "
                f"WHERE name ILIKE '{sanitised}')")
    if isinstance(stat_filter, MissionFilter):
        sanitised = utils.sanitize_string((stat_filter.period or '')[8:].strip())
        return (f"mission_id IN (SELECT id FROM missions "
                f"WHERE mission_name ILIKE '%%{sanitised}%%')")
    if isinstance(stat_filter, PeriodFilter):
        period = stat_filter.period
        period = period[7:].strip() if period and period.startswith('period:') else period
        if period in (None, 'all'):
            return "1 = 1"
        if period == 'yesterday':
            return "DATE_TRUNC('day', time) = current_date - 1"
        if period == 'today':
            return "DATE_TRUNC('day', time) = current_date"
        if period in PeriodFilter.list(None):
            interval_lit = PeriodFilter._interval_from_period(period)
            return f"time > ((now() AT TIME ZONE 'utc') - interval '{interval_lit}')"
        if isinstance(period, str) and '-' in period:
            start, end = [p.strip() for p in period.split('-', 1)]
            if _TRAILING_PERIOD.match(end):
                return f"time > ((now() AT TIME ZONE 'utc') - interval '{end}')"
            start_dt = PeriodFilter.parse_date(start) if start else datetime(year=1970, month=1, day=1)
            end_dt = PeriodFilter.parse_date(end) if end else datetime.now(tz=timezone.utc)
            return (f"time >= '{start_dt.strftime('%Y-%m-%d %H:%M:%S')}'::TIMESTAMP "
                    f"AND time <= '{end_dt.strftime('%Y-%m-%d %H:%M:%S')}'")
        return "1 = 1"
    raise TypeError(f"no serverstats window for {type(stat_filter).__name__}")


def window_days(value: Any, period: str) -> int:
    """The window a caller asked for, or the period's own day count when it asked for nothing valid.

    A value outside :data:`MIN_WINDOW_DAYS` .. :data:`MAX_WINDOW_DAYS`, or one that is not a whole
    number, is never an error: it falls back to :func:`period_days`. The day count reaches a
    statement as a bound integer, never as text.
    """
    try:
        days = float(str(value).strip())
    except (TypeError, ValueError):
        return period_days(period)
    if not days.is_integer() or not MIN_WINDOW_DAYS <= days <= MAX_WINDOW_DAYS:
        return period_days(period)
    return int(days)


def node_period(period: str | None) -> str:
    """The canonical node-stats period name for *period*; anything unknown is the command's default."""
    wanted = (period or "").strip().lower()
    return wanted if wanted in NODE_STATS_PERIODS else NODE_STATS_DEFAULT_PERIOD


# ── Server statistics ───────────────────────────────────────────────────────


async def server_usage(pool: Any, *, server_name: str | None = None, period_clause: str = "1 = 1",
                       server_filter: str = "!.*") -> list[dict]:
    """Playtime, players, Discord members, sessions, missions and new players per server.

    One row is one session, so ``sessions`` is a row count. ``new_players`` counts the players
    whose FIRST session of the installation falls inside the period — the meaning
    :func:`unique_users` gives the word, not every player seen in the window.
    """
    sql = f"""
        WITH first_visit AS (
            SELECT s.player_ucid
            FROM (
                SELECT player_ucid, MIN(first_seen) AS hop_on
                FROM mv_player_first_seen
                {_mv_where(server_name)}
                GROUP BY player_ucid
            ) s
            WHERE {period_clause}
        )
        SELECT trim(regexp_replace(m.server_name, '{server_filter}', '', 'g')) AS server_name,
               ROUND(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))) / 3600) AS playtime,
               COUNT(DISTINCT s.player_ucid) AS players,
               COUNT(DISTINCT p.discord_id) AS members,
               COUNT(*) AS sessions,
               COUNT(DISTINCT m.id) AS missions,
               COUNT(DISTINCT fv.player_ucid) AS new_players
        FROM missions m
        JOIN statistics s ON m.id = s.mission_id
        JOIN players p ON s.player_ucid = p.ucid
        LEFT JOIN first_visit fv ON fv.player_ucid = s.player_ucid
        WHERE s.hop_off IS NOT NULL
        {_where(server_name)}
        AND {period_clause}
        GROUP BY 1
        ORDER BY 2 DESC
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def server_top_theatres(pool: Any, *, server_name: str | None = None,
                              period_clause: str = "1 = 1",
                              server_filter: str = "!.*") -> list[dict]:
    """The theatre of most playtime for EACH server — one row per server."""
    sql = f"""
        WITH per_theatre AS (
            SELECT trim(regexp_replace(m.server_name, '{server_filter}', '', 'g')) AS server_name,
                   m.mission_theatre,
                   COALESCE(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))), 0) AS playtime
            FROM missions m
            JOIN statistics s ON m.id = s.mission_id
            WHERE s.hop_off IS NOT NULL
            {_where(server_name)}
            AND {period_clause}
            GROUP BY 1, 2
        )
        SELECT DISTINCT ON (server_name) server_name, mission_theatre
        FROM per_theatre
        ORDER BY server_name, playtime DESC, mission_theatre
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def server_cluster(pool: Any, *, server_name: str | None = None,
                         period_clause: str = "1 = 1") -> list[dict]:
    """One row for the whole scope: sessions, playtime, new players, rates and means.

    ``players_distinct`` is a ``COUNT(DISTINCT player_ucid)`` over the whole scope, never the sum
    of the per-server distinct counts. ``returning_rate`` is the share of those players that were
    not new in the period; ``avg_session`` is the mean session length in hours.
    """
    sql = f"""
        WITH first_visit AS (
            SELECT s.player_ucid
            FROM (
                SELECT player_ucid, MIN(first_seen) AS hop_on
                FROM mv_player_first_seen
                {_mv_where(server_name)}
                GROUP BY player_ucid
            ) s
            WHERE {period_clause}
        ),
        sessions AS (
            SELECT s.player_ucid,
                   EXTRACT(EPOCH FROM (s.hop_off - s.hop_on)) AS seconds
            FROM statistics s
            JOIN missions m ON m.id = s.mission_id
            WHERE s.hop_off IS NOT NULL
            {_where(server_name)}
            AND {period_clause}
        )
        SELECT COUNT(*) AS sessions,
               COALESCE(ROUND(SUM(s.seconds) / 3600), 0) AS playtime,
               COUNT(DISTINCT s.player_ucid) AS players_distinct,
               COUNT(DISTINCT fv.player_ucid) AS new_players,
               ROUND((COUNT(DISTINCT s.player_ucid) - COUNT(DISTINCT fv.player_ucid))::numeric
                     / NULLIF(COUNT(DISTINCT s.player_ucid), 0), 4) AS returning_rate,
               ROUND((COALESCE(SUM(s.seconds), 0) / NULLIF(COUNT(*), 0) / 3600)::numeric, 2) AS avg_session
        FROM sessions s
        LEFT JOIN first_visit fv ON fv.player_ucid = s.player_ucid
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def weekly_frequency(pool: Any, *, server_name: str | None = None,
                           window_days: int = DEFAULT_WINDOW_DAYS) -> list[dict]:
    """Per ISO week of the last *window_days*: session count and distinct players."""
    sql = f"""
        SELECT to_char(date_trunc('week', s.hop_on), 'IYYY-"W"IW') AS week,
               COUNT(*) AS sessions,
               COUNT(DISTINCT s.player_ucid) AS players
        FROM missions m
        JOIN statistics s ON m.id = s.mission_id
        WHERE s.hop_off IS NOT NULL
        {_where(server_name)}
        AND s.hop_on > (now() AT TIME ZONE 'utc') - make_interval(days => %(window_days)s)
        GROUP BY 1
        ORDER BY 1
    """
    return await _rows(pool, sql, {"server_name": server_name, "window_days": int(window_days)})


async def top_theatres(pool: Any, *, server_name: str | None = None,
                       period_clause: str = "1 = 1") -> list[dict]:
    """Playtime per mission theatre, longest first."""
    sql = f"""
        SELECT m.mission_theatre,
               COALESCE(ROUND(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))) / 3600), 0) AS playtime
        FROM missions m, statistics s
        WHERE m.id = s.mission_id
        {_where(server_name)}
        AND {period_clause}
        GROUP BY 1
        ORDER BY 2 DESC
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def top_missions(pool: Any, *, server_name: str | None = None, period_clause: str = "1 = 1",
                       limit: int = SERVER_STATS_MISSION_LIMIT,
                       mission_filter: str = "!.*") -> list[dict]:
    """The *limit* most played missions."""
    sql = f"""
        SELECT trim(regexp_replace(m.mission_name, '{mission_filter}', ' ', 'g')) AS mission_name,
               ROUND(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))) / 3600) AS playtime
        FROM missions m, statistics s
        WHERE m.id = s.mission_id
        AND s.hop_off IS NOT NULL
        {_where(server_name)}
        AND {period_clause}
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT {_limit(limit)}
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def top_modules(pool: Any, *, server_name: str | None = None, period_clause: str = "1 = 1",
                      limit: int = SERVER_STATS_MODULE_LIMIT) -> list[dict]:
    """The *limit* most used modules: playtime, distinct players and use count per slot."""
    sql = f"""
        SELECT s.slot, COUNT(s.slot) AS num_usage,
               COALESCE(ROUND(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))) / 3600),0) AS playtime,
               COUNT(DISTINCT s.player_ucid) AS players
        FROM missions m, statistics s
        WHERE m.id = s.mission_id
        {_where(server_name)}
        AND {period_clause}
        GROUP BY s.slot
        ORDER BY 3 DESC
        LIMIT {_limit(limit)}
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def unique_users(pool: Any, *, server_name: str | None = None,
                       period_clause: str = "1 = 1", grain: str = "day") -> list[dict]:
    """Per bucket of the period: all distinct players seen, and those seen for the first time.

    The series comes from the READ's OWN rows (its first session to its last), not from an interval
    the caller guessed: the period is stated by *period_clause* — the bot's ``PeriodFilter`` output,
    the same clause every other read here takes — so the calendar windows (``today``, ``yesterday``)
    are served exactly, and a period expressed as a span rather than an interval cannot silently fall
    back to a default window.

    *grain* is ``day`` or ``week`` and is the bucket the counts are taken at, never an aggregation
    of the finer one: a player flying three days of one week counts ONCE in that week, which is what
    ``COUNT(DISTINCT …)`` per bucket gives and what summing daily counts cannot. An unknown grain
    reads ``day``. A bucket inside the span with no session keeps its row (a zero), because the
    series is generated across the span; buckets before the first or after the last belong to none.
    """
    grain = grain if grain in ("day", "week") else "day"
    step, width = ("1 week", "7 days") if grain == "week" else ("1 day", "1 day")
    sql = f"""
        WITH players_join AS (
            SELECT
                player_ucid,
                MIN(DATE(first_seen)) AS join_date
            FROM mv_player_first_seen
            GROUP BY player_ucid
        ),
        scoped AS (
            SELECT s.player_ucid,
                   DATE(s.hop_on) AS first_day,
                   DATE(s.hop_off) AS last_day,
                   pj.join_date
            FROM statistics s
            INNER JOIN missions m ON s.mission_id = m.id {_where(server_name)}
            AND {period_clause}
            LEFT JOIN players_join pj ON s.player_ucid = pj.player_ucid
        ),
        date_series AS (
            SELECT generate_series(date_trunc('{grain}', MIN(first_day)),
                                   date_trunc('{grain}', MAX(last_day)),
                                   INTERVAL '{step}')::DATE AS date
            FROM scoped
        ),
        buckets AS (
            SELECT gs.bucket::DATE AS date,
                   COUNT(DISTINCT s.player_ucid) AS total_players,
                   COUNT(DISTINCT
                       CASE WHEN s.join_date >= gs.bucket::DATE
                             AND s.join_date < gs.bucket::DATE + INTERVAL '{width}'
                            THEN s.player_ucid ELSE NULL END) AS new_players
            FROM scoped s
            CROSS JOIN LATERAL generate_series(
                date_trunc('{grain}', s.first_day),
                date_trunc('{grain}', s.last_day),
                INTERVAL '{step}') AS gs(bucket)
            GROUP BY gs.bucket
        )
        SELECT
            ds.date AS date,
            COALESCE(b.total_players, 0) AS total_players,
            COALESCE(b.new_players, 0) AS new_players
        FROM date_series ds
        LEFT JOIN buckets b ON b.date = ds.date
        ORDER BY ds.date
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def users_per_day_time(pool: Any, *, server_name: str | None = None,
                             period_clause: str = "1 = 1",
                             interval: str | None = None) -> list[dict]:
    """Distinct players per weekday (1-7) and hour (00-23).

    The window is *period_clause* — the bot's ``PeriodFilter`` output — over ``statistics``; an
    explicit *interval* is the console's day-count path and still accepted.
    """
    window = (f"s.hop_on > (now() at time zone 'UTC') - interval '{interval}'"
              if interval is not None else period_clause)
    sql = f"""
        SELECT to_char(s.hop_on, 'ID') as weekday, to_char(h.time, 'HH24') AS hour,
               COUNT(DISTINCT s.player_ucid) AS players
        FROM statistics s, missions m, generate_series(current_date, current_date + 1, INTERVAL '1 hour') h
        WHERE date_part('hour', h.time) BETWEEN date_part('hour', s.hop_on) AND date_part('hour', s.hop_off)
        AND s.mission_id = m.id
        {_where(server_name)}
        AND ({window})
        GROUP BY 1, 2
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def user_retention(pool: Any, *, server_name: str | None = None,
                         period_clause: str = "1 = 1",
                         interval: str | None = None, grain: str = "day") -> list[dict]:
    """Per bucket: players whose first visit fell in it, and how many of them came back.

    The bucket grid spans the scoped rows' own first to last day — never a guessed interval —
    and is daily or weekly by *grain*. *interval* is the console's day-count window and
    *period_clause* the report's period filter; one of them scopes the rows.
    """
    grain = grain if grain in ("day", "week") else "day"
    step = "1 week" if grain == "week" else "1 day"
    window = (f"s.hop_on > (now() AT TIME ZONE 'utc') - INTERVAL '{interval}'"
              if interval is not None else period_clause)
    activity_join = f"JOIN missions m ON s.mission_id = m.id {_where(server_name)}"
    sql = f"""
        WITH scoped AS (
            SELECT s.player_ucid, DATE(s.hop_on) AS hop_day
            FROM statistics s
            JOIN missions m ON s.mission_id = m.id
            WHERE ({window})
            {_where(server_name)}
        ),
        bounds AS (
            SELECT MIN(hop_day) AS first_day, MAX(hop_day) AS last_day
            FROM scoped
        ),
        date_series AS (
            SELECT generate_series(date_trunc('{grain}', b.first_day),
                                   date_trunc('{grain}', b.last_day),
                                   INTERVAL '{step}')::DATE AS date
            FROM bounds b
            WHERE b.first_day IS NOT NULL
        ),
        first_visit AS (
            SELECT player_ucid, first_date
            FROM (
                SELECT s.player_ucid,
                       MIN(DATE(s.first_seen)) AS first_date
                FROM mv_player_first_seen s
                {_mv_where(server_name)}
                GROUP BY s.player_ucid
            ) fv
            WHERE fv.first_date >= (SELECT first_day FROM bounds)
              AND fv.first_date <= (SELECT last_day FROM bounds)
        ),
        activity AS (
            SELECT
                s.player_ucid,
                MAX(DATE(s.hop_on)) AS last_date
            FROM statistics s
            {activity_join}
            GROUP BY s.player_ucid
        )
        SELECT
            ds.date AS first_date,
            COALESCE(COUNT(DISTINCT fv.player_ucid), 0) AS new_users,
            COALESCE(COUNT(DISTINCT CASE WHEN a.last_date > fv.first_date THEN fv.player_ucid ELSE NULL END), 0) AS retained_users
        FROM date_series ds
        LEFT JOIN first_visit fv ON date_trunc('{grain}', fv.first_date)::DATE = ds.date
        LEFT JOIN activity a ON fv.player_ucid = a.player_ucid
        GROUP BY ds.date
        ORDER BY ds.date
    """
    return await _rows(pool, sql, {"server_name": server_name})


def engagement_bin_width(span: int) -> int:
    """The days-present bin width for a window spanning *span* days.

    The ladder is :data:`ENGAGEMENT_BIN_LADDER`: single days up to 31 days, 7-day bins up to 180
    days, 30-day bins beyond.
    """
    span = max(1, int(span))
    for limit, width in ENGAGEMENT_BIN_LADDER:
        if limit is None or span <= limit:
            return width
    return ENGAGEMENT_BIN_LADDER[-1][1]


def bucket_user_engagement(rows: list[dict]) -> list[dict]:
    """Group per-day ``user_engagement`` rows into the bins of :func:`engagement_bin_width`.

    The bins cover ``1..max(days_present)`` exactly once: bin ``k`` holds days
    ``(k-1)*width+1 .. min(k*width, span)``. ``days_present`` in the returned row is the bin label
    (``'1'`` for single days, ``'8-14'`` for a range); ``bucket_start``/``bucket_end`` carry the
    numeric bounds.
    """
    if not rows:
        return []
    span = max(int(row['days_present']) for row in rows)
    width = engagement_bin_width(span)
    totals = {
        start: {'new_player_count': 0, 'returning_player_count': 0}
        for start in range(1, span + 1, width)
    }
    for row in rows:
        day = int(row['days_present'])
        if day < 1 or day > span:
            continue
        start = ((day - 1) // width) * width + 1
        bucket = totals[start]
        bucket['new_player_count'] += int(row.get('new_player_count') or 0)
        bucket['returning_player_count'] += int(row.get('returning_player_count') or 0)
    out = []
    for start in range(1, span + 1, width):
        end = min(start + width - 1, span)
        label = str(start) if width == 1 else f'{start}-{end}'
        out.append({
            'days_present': label,
            'bucket_start': start,
            'bucket_end': end,
            'new_player_count': totals[start]['new_player_count'],
            'returning_player_count': totals[start]['returning_player_count'],
        })
    return out


async def user_engagement(pool: Any, *, server_name: str | None = None,
                          period_clause: str = "1 = 1",
                          interval: str | None = None) -> list[dict]:
    """Per days-present bin: new and returning players in the scoped period.

    The statement yields one row per day 1..the window's span; :func:`bucket_user_engagement` then
    groups them by the span's bin width so a long window is a readable number of bars.
    """
    window = (f"s.hop_on >= (now() AT TIME ZONE 'utc') - INTERVAL '{interval}'"
              if interval is not None else period_clause)
    sql = f"""
        WITH first_seen AS (
            SELECT
                s.player_ucid,
                MIN(s.first_seen) AS first_seen
            FROM
                mv_player_first_seen s
            GROUP BY s.player_ucid
        ),
        scoped AS (
            SELECT s.player_ucid, s.hop_on
            FROM statistics s
            LEFT JOIN missions m ON s.mission_id = m.id
            WHERE ({window})
            {_where(server_name)}
        ),
        bounds AS (
            SELECT MIN(hop_on) AS window_start, MAX(hop_on) AS window_end
            FROM scoped
        ),
        player_days AS (
            SELECT
                s.player_ucid,
                COUNT(DISTINCT DATE(s.hop_on)) AS days_present,
                CASE WHEN f.first_seen >= b.window_start THEN true ELSE false END AS is_new
            FROM
                scoped s
                LEFT JOIN first_seen f ON s.player_ucid = f.player_ucid
                CROSS JOIN bounds b
            GROUP BY s.player_ucid, f.first_seen, b.window_start
        ),
        retention AS (
            SELECT
                days_present,
                COUNT(player_ucid) FILTER (WHERE is_new) AS new_player_count,
                COUNT(player_ucid) FILTER (WHERE NOT is_new) AS returning_player_count
            FROM player_days
            GROUP BY days_present
        ),
        date_series AS (
            SELECT generate_series(1, COALESCE((
                SELECT GREATEST(1, DATE_PART('day', window_end - window_start)::INTEGER + 1)
                FROM bounds
            ), 1)) AS date
        )
        SELECT
            ds.date AS days_present,
            COALESCE(r.new_player_count, 0) AS new_player_count,
            COALESCE(r.returning_player_count, 0) AS returning_player_count
        FROM
            date_series ds
            LEFT JOIN retention r ON r.days_present = ds.date
        ORDER BY ds.date
     """
    return bucket_user_engagement(await _rows(pool, sql, {"server_name": server_name}))


async def users_per_mission_time(pool: Any, *, server_name: str | None = None,
                                 period_clause: str = "1 = 1",
                                 interval: str | None = None) -> list[dict]:
    """Average users per hour of mission time, over the ``serverstats.time`` window.

    The ``serverstats`` table has no ``s.hop_on`` column, so its window is *period_clause* as
    translated by :func:`mission_time_clause` (or an explicit *interval*).
    """
    window = (f"time > (now() at time zone 'UTC') - interval '{interval}'"
              if interval is not None else period_clause)
    where_clause = "AND server_name = %(server_name)s" if server_name else ""
    inner_sql = f"""
        SELECT mission_time / 3600 AS time, users
        FROM serverstats
        WHERE mission_time IS NOT NULL
        AND ({window})
        {where_clause}
    """
    sql = f"""
        SELECT time::INTEGER, avg(users)::DECIMAL AS users FROM (
            {inner_sql}
        ) s
        GROUP BY 1 ORDER BY 1
    """
    return await _rows(pool, sql, {"server_name": server_name})


async def server_load(pool: Any, *, node: str | None = None, period_clause: str = "1 = 1",
                      server_name: str | None = None) -> list[dict]:
    """Per minute: users, CPU, memory, disk, network, FPS and ping — aggregated for a node."""
    inner_sql = f"""
        SELECT date_trunc('minute', time) AS time, AVG(users) AS users, AVG(cpu) AS cpu,
               AVG(CASE WHEN mem_total-mem_ram < 0 THEN 0 ELSE mem_total-mem_ram END)/(1024*1024) AS mem_paged,
               AVG(mem_ram)/(1024*1024) AS mem_ram,
               SUM(read_bytes)/1024 AS read,
               SUM(write_bytes)/1024 AS write,
               ROUND(AVG(bytes_sent)) AS sent,
               ROUND(AVG(bytes_recv)) AS recv,
               ROUND(AVG(fps), 2) AS fps,
               ROUND(AVG(ping), 2) AS ping
        FROM serverstats
        WHERE {period_clause}
        and time < (now() at time zone 'UTC')
    """
    if node:
        inner_sql += "AND node = %(node)s"
    if server_name:
        sql = f"""
            {inner_sql}
            AND server_name = %(server_name)s
            GROUP BY 1 ORDER BY 1
        """
    else:
        sql = f"""
            SELECT time, SUM(users) AS users, SUM(cpu) AS cpu, SUM(mem_paged) AS mem_paged, SUM(mem_ram) AS mem_ram,
                         SUM(read) AS read, SUM(write) AS write, ROUND(AVG(sent)) AS sent, ROUND(AVG(recv)) AS recv,
                         ROUND(AVG(fps), 2) AS fps, ROUND(AVG(ping), 2) AS ping
            FROM (
                {inner_sql}
                GROUP BY 1, server_name
            ) x
            GROUP BY 1 ORDER BY 1
        """
    return await _rows(pool, sql, {"node": node, "server_name": server_name})


# ── Node statistics ────────────────────────────────────────────────────────


async def node_stats(pool: Any, *, node: str, period: str = NODE_STATS_DEFAULT_PERIOD,
                     pool_name: str | None = None) -> list[dict]:
    """Per minute: pool availability, queued requests, wait time and both queues, for one node.

    ``pool_name`` restricts the read to that pool's rows. Without it the rows are reduced to one
    sample per minute across every pool the node wrote: ``pool_available`` is the MINIMUM of the
    minute's pools (the worst pool's free connections), the queue and wait figures their maximum,
    and the two node-wide columns are the same on every pool row. A node that wrote a single pool
    reads exactly as before.
    """
    if pool_name:
        sql = """
            SELECT date_trunc('minute', time) AS time, pool_available, requests_queued,
                   requests_wait_ms, dcs_queue, asyncio_queue
            FROM nodestats
            WHERE time > ((NOW() AT TIME ZONE 'UTC') - ('1 ' || %(period)s)::interval)
            AND node = %(node)s
            AND pool = %(pool)s
            ORDER BY 1
        """
        params = {"period": node_period(period), "node": node, "pool": pool_name}
        return await _rows(pool, sql, params)
    sql = """
        SELECT date_trunc('minute', time) AS time,
               MIN(pool_available) AS pool_available,
               MAX(requests_queued) AS requests_queued,
               MAX(requests_wait_ms) AS requests_wait_ms,
               MAX(dcs_queue) AS dcs_queue,
               MAX(asyncio_queue) AS asyncio_queue
        FROM nodestats
        WHERE time > ((NOW() AT TIME ZONE 'UTC') - ('1 ' || %(period)s)::interval)
        AND node = %(node)s
        GROUP BY 1
        ORDER BY 1
    """
    return await _rows(pool, sql, {"period": node_period(period), "node": node})


async def node_stats_by_pool(pool: Any, *, node: str,
                             period: str = NODE_STATS_DEFAULT_PERIOD) -> list[dict]:
    """Per minute and per pool: one row per pool the node wrote, its ``pool`` column intact.

    Same columns and minute grid as :func:`node_stats`, plus the pool name, so the figure can draw
    one line per pool. A minute a pool did not write simply has no row for that pool.
    """
    sql = """
        SELECT date_trunc('minute', time) AS time, pool,
               MAX(pool_available) AS pool_available,
               MAX(requests_queued) AS requests_queued,
               MAX(requests_wait_ms) AS requests_wait_ms,
               MAX(dcs_queue) AS dcs_queue,
               MAX(asyncio_queue) AS asyncio_queue
        FROM nodestats
        WHERE time > ((NOW() AT TIME ZONE 'UTC') - ('1 ' || %(period)s)::interval)
        AND node = %(node)s
        GROUP BY 1, 2
        ORDER BY 1, 2
    """
    return await _rows(pool, sql, {"period": node_period(period), "node": node})


# ── Load series ────────────────────────────────────────────────────────────

#: The load series' fixed-width windows: scale name → (bucket width in seconds, bucket count).
#: The right edge is NOW; the left edge is ``(points - 1)`` buckets before it.
LOAD_SCALES: dict[str, tuple[int, int]] = {
    "1h": (60, 60),
    "6h": (300, 72),
    "24h": (300, 288),
    "7d": (3600, 168),
    "30d": (3600, 720),
}

#: The window when the caller names no published scale.
LOAD_DEFAULT_SCALE = "24h"

#: The sparkline length on the node table: one value per minute for the last hour.
LOAD_SPARK_POINTS = 60


def load_scale(scale: Any) -> tuple[str, int, int]:
    """The published scale *scale* resolves to, its bucket width in seconds and its bucket count.

    An unpublished name is :data:`LOAD_DEFAULT_SCALE`, never an error and never SQL: the three
    values come from :data:`LOAD_SCALES`, so a caller string only ever selects a row of that table.
    """
    wanted = str(scale or "").strip().lower()
    if wanted not in LOAD_SCALES:
        wanted = LOAD_DEFAULT_SCALE
    seconds, points = LOAD_SCALES[wanted]
    return wanted, seconds, points


def _utc_floor(seconds: int, *, at: float | None = None) -> datetime:
    """The last bucket edge at or before *at* (default: now), in UTC, as a naive datetime."""
    moment = datetime.now(timezone.utc) if at is None else datetime.fromtimestamp(at, timezone.utc)
    moment = moment.replace(microsecond=0, tzinfo=None)
    offset = int(moment.replace(tzinfo=timezone.utc).timestamp()) % seconds
    return moment - timedelta(seconds=offset)


def _load_scope(node: str | None, server_name: str | None) -> str:
    """The row restriction the load reads carry, as bound parameters, or nothing for the cluster."""
    clause = ""
    if node:
        clause += "\n        AND node = %(node)s"
    if server_name:
        clause += "\n        AND server_name = %(server_name)s"
    return clause


def _bucket(value: str) -> str:
    """The SQL expression flooring a ``serverstats.time`` column onto :data:`LOAD_SCALES` edges."""
    return (f"(to_timestamp(floor(extract(epoch FROM {value}) / %(bucket_seconds)s)"
            f" * %(bucket_seconds)s) AT TIME ZONE 'utc')")


async def load_series(pool: Any, *, node: str | None = None, server_name: str | None = None,
                      scale: Any = LOAD_DEFAULT_SCALE) -> dict:
    """The load series of a window: one row per bucket, the node table's aggregate and its sparks.

    The window is fixed width with its right edge on the current bucket; ``scale`` only selects a
    row of :data:`LOAD_SCALES`, so the bucket width and count never come from a caller string.

    Scope is *node* (one node), *server_name* (one server) or neither (the whole installation).
    Players and CPU are additive across servers: each server is reduced to one row per minute
    first, and a bucket's figure is the mean of that minute's sums — the same figure
    :func:`server_load` hands the Discord report, so the console and ``/serverstats`` cannot
    disagree. Every other column is the mean of its rows, which for a single server is its own
    reading. A bucket with no rows carries ``None`` figures —
    never ``0``, which would read as an idle server rather than a missing write.

    ``nodes`` is the node roster of the ``nodestats`` table, each with its mean figures over the
    same window and ``spark``: its players per minute over the last
    :data:`LOAD_SPARK_POINTS` minutes, ``None`` where nothing was written.

    ``pools`` is the per-bucket pool series: one row per (bucket, node, pool) the window wrote,
    each carrying the five ``nodestats`` figures bucketed on the same grid as ``series``. A bucket
    a pool did not write has no row; the reader turns the missing bucket into a gap.
    """
    resolved, seconds, points = load_scale(scale)
    end = _utc_floor(seconds)
    start = end - timedelta(seconds=seconds * (points - 1))
    params = {"node": (node or "").strip() or None,
              "server_name": (server_name or "").strip() or None,
              "bucket_seconds": seconds, "points": points,
              "start": start, "end": end}
    scope = _load_scope(params["node"], params["server_name"])
    node_filter = "\n        AND node = %(node)s" if params["node"] else ""
    node_where = "\n        WHERE node = %(node)s" if params["node"] else ""

    series_sql = f"""
        WITH grid AS (
            SELECT generate_series(%(start)s::timestamp, %(end)s::timestamp,
                                   make_interval(secs => %(bucket_seconds)s)) AS bucket
        ),
        per_server AS (
            SELECT {_bucket('time')} AS bucket,
                   date_trunc('minute', time) AS minute,
                   server_name,
                   AVG(users) AS users,
                   AVG(cpu) AS cpu,
                   AVG(mem_ram) / 1048576 AS mem_ram,
                   AVG(GREATEST(mem_total - mem_ram, 0)) / 1048576 AS mem_paged,
                   SUM(read_bytes) / 1024 AS read,
                   SUM(write_bytes) / 1024 AS write,
                   AVG(bytes_sent) AS sent,
                   AVG(bytes_recv) AS recv,
                   AVG(fps) AS fps,
                   AVG(ping) AS ping
            FROM serverstats
            WHERE time >= %(start)s
            AND time < %(end)s + make_interval(secs => %(bucket_seconds)s)
            {scope}
            GROUP BY 1, 2, 3
        ),
        per_minute AS (
            SELECT bucket,
                   minute,
                   SUM(users) AS users,
                   SUM(cpu) AS cpu,
                   AVG(mem_ram) AS mem_ram,
                   AVG(mem_paged) AS mem_paged,
                   AVG(read) AS read,
                   AVG(write) AS write,
                   AVG(sent) AS sent,
                   AVG(recv) AS recv,
                   AVG(fps) AS fps,
                   AVG(ping) AS ping
            FROM per_server
            GROUP BY 1, 2
        )
        SELECT g.bucket AS time,
               AVG(pm.users) AS players,
               AVG(pm.cpu) AS cpu,
               AVG(pm.mem_ram) AS mem_ram,
               AVG(pm.mem_paged) AS mem_paged,
               AVG(pm.read) AS read,
               AVG(pm.write) AS write,
               AVG(pm.sent) AS sent,
               AVG(pm.recv) AS recv,
               AVG(pm.fps) AS fps,
               AVG(pm.ping) AS ping
        FROM grid g
        LEFT JOIN per_minute pm ON pm.bucket = g.bucket
        GROUP BY g.bucket
        ORDER BY g.bucket
    """
    nodes_sql = f"""
        WITH roster AS (
            SELECT DISTINCT node FROM nodestats
            {node_where}
        ),
        win AS (
            SELECT node,
                   pool,
                   ROUND(AVG(pool_available)) AS pool_available,
                   ROUND(AVG(requests_queued)) AS requests_queued,
                   ROUND(AVG(requests_wait_ms)) AS requests_wait_ms,
                   ROUND(AVG(dcs_queue)) AS dcs_queue,
                   ROUND(AVG(asyncio_queue)) AS asyncio_queue
            FROM nodestats
            WHERE time >= %(start)s
            AND time < %(end)s + make_interval(secs => %(bucket_seconds)s)
            {node_filter}
            GROUP BY node, pool
        )
        SELECT r.node AS node, w.pool AS pool, w.pool_available, w.requests_queued,
               w.requests_wait_ms, w.dcs_queue, w.asyncio_queue
        FROM roster r
        LEFT JOIN win w ON w.node = r.node
        ORDER BY r.node, w.pool
    """
    now_bucket = _bucket("(now() AT TIME ZONE 'utc')")
    spark_sql = f"""
        WITH roster AS (
            SELECT DISTINCT node FROM nodestats
            {node_where}
        ),
        last_minute AS (
            SELECT {now_bucket} AS m
        ),
        minutes AS (
            SELECT generate_series(lm.m - make_interval(secs => %(spark_span)s), lm.m,
                                   make_interval(secs => 60)) AS m
            FROM last_minute lm
        ),
        per_minute AS (
            SELECT {_bucket('time')} AS m, node, SUM(users) AS users
            FROM serverstats
            WHERE time >= (SELECT m FROM last_minute) - make_interval(secs => %(spark_span)s)
            AND time < (now() AT TIME ZONE 'utc')
            {scope}
            GROUP BY 1, 2
        )
        SELECT mi.m AS time, r.node AS node, pm.users AS users
        FROM minutes mi
        CROSS JOIN roster r
        LEFT JOIN per_minute pm ON pm.m = mi.m AND pm.node = r.node
        ORDER BY r.node, mi.m
    """
    pools_sql = f"""
        SELECT {_bucket('time')} AS time,
               node,
               pool,
               AVG(pool_available) AS pool_available,
               AVG(requests_queued) AS requests_queued,
               AVG(requests_wait_ms) AS requests_wait_ms,
               AVG(dcs_queue) AS dcs_queue,
               AVG(asyncio_queue) AS asyncio_queue
        FROM nodestats
        WHERE time >= %(start)s
        AND time < %(end)s + make_interval(secs => %(bucket_seconds)s)
        {node_filter}
        GROUP BY 1, 2, 3
        ORDER BY 1, 2, 3
    """
    spark_seconds = 60
    spark_params = dict(params, bucket_seconds=spark_seconds,
                        spark_span=spark_seconds * (LOAD_SPARK_POINTS - 1))

    series = await _rows(pool, series_sql, params)
    nodes = await _rows(pool, nodes_sql, params)
    sparks = await _rows(pool, spark_sql, spark_params)
    pool_rows = await _rows(pool, pools_sql, params)

    spark_by_node: dict[Any, list] = {}
    for row in sparks:
        spark_by_node.setdefault(row.get("node"), []).append(row.get("users"))

    return {
        "scale": resolved,
        "window": {"start": start, "end": end,
                   "bucket_seconds": seconds, "points": points},
        "series": [{"time": row.get("time"),
                    "players": row.get("players"),
                    "cpu": row.get("cpu"),
                    "mem_ram": row.get("mem_ram"),
                    "mem_paged": row.get("mem_paged"),
                    "read": row.get("read"),
                    "write": row.get("write"),
                    "sent": row.get("sent"),
                    "recv": row.get("recv"),
                    "fps": row.get("fps"),
                    "ping": row.get("ping")} for row in series],
        "nodes": [{"node": row.get("node"),
                   "pool": row.get("pool"),
                   "pool_available": row.get("pool_available"),
                   "requests_queued": row.get("requests_queued"),
                   "requests_wait_ms": row.get("requests_wait_ms"),
                   "dcs_queue": row.get("dcs_queue"),
                   "asyncio_queue": row.get("asyncio_queue"),
                   "spark": spark_by_node.get(row.get("node"), [])} for row in nodes],
        "pools": [{"time": row.get("time"),
                   "node": row.get("node"),
                   "pool": row.get("pool"),
                   "pool_available": row.get("pool_available"),
                   "requests_queued": row.get("requests_queued"),
                   "requests_wait_ms": row.get("requests_wait_ms"),
                   "dcs_queue": row.get("dcs_queue"),
                   "asyncio_queue": row.get("asyncio_queue")} for row in pool_rows],
    }
