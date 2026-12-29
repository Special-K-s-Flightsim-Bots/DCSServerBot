"""The public site's read layer: every figure a community page shows, scoped to one site.

ONE RULE, APPLIED BY EVERY FUNCTION. Each function takes the resolved
:class:`~services.webservice.sites.SiteContext` and binds the site's server names into the
statement as an array — ``server_name = ANY(%(servers)s::text[])`` — so a figure can never be
read across the groups the cluster holds. The names come from ``site.servers``, which
``sites.py`` resolved from ``servers.yaml``'s ``managed_by`` (root = the untagged servers). Nothing
here re-reads that configuration and nothing accepts a bare server name: a missing site raises
:class:`ValueError` instead of running an installation-wide query.

WHICH TABLE ANSWERS WHICH READ
------------------------------
* LISTS AND LEADERBOARDS -> ``mv_site_pilot_totals``. One row per (server, pilot) carrying the
  metric list's sums, the session count and the takeoff/landing/ejection sums, refreshed by the
  userstats plugin each hour, so a ranked read aggregates the site's servers (~1.6 rows per
  pilot) instead of the per-airframe rows ``mv_statistics`` holds (~4 rows per pilot at three times
  the width). The aggregate carries no mission timestamp, so a leaderboard for a bounded PERIOD is
  the one place that reads ``statistics`` JOIN ``missions``; the column expressions are shared by
  both branches (:data:`COLUMN_SQL`), never written twice.
* THE FAVOURITE AIRFRAME OF EVERY PILOT -> ``mv_site_pilot_aircraft`` (one row per server, pilot and
  slot). The leaderboard's page state is read first and this view then answers the top slot for
  that page's pilots only, so the join is never on the ranking path.
* ONE PILOT'S DETAIL, PER AIRCRAFT, PER MISSION, PER WEEK -> ``statistics`` JOIN ``missions``.
  The materialized view aggregates the mission link away. Each of those statements is bound to the
  UCIDs of ONE pilot (``s.player_ucid = ANY(...)``), so ``idx_statistics_player_ucid`` answers it:
  a profile is an indexed read of one pilot's rows, never a scan of the table. That is why the
  recent-sorties list (the newest :data:`PILOT_RECENT_SESSIONS` sessions) is served from the same
  statement family rather than from an aggregate.
* THE COMMUNITY READOUTS -> three aggregates, none of them the raw join. ``mv_site_activity``
  (per server, per ISO week) carries the closed-session sums the strip adds up and the takeoff sums
  the weekly sorties panel draws; ``mv_site_pilots``
  (one row per pilot per server) carries the two most recent ISO weeks that pilot was active on that
  server; ``mv_site_missions`` (one row per server) counts the missions that have at least one
  session. The per-server, per-week grain answers neither DISTINCT figure: a site-wide pilot count
  is a UNION of the servers' pilot sets, not a sum of them, and a mission can span two ISO weeks, so
  its weekly counts do not add up to the distinct total. Those two key sets are the reason for the
  two smaller views. All three are refreshed by the userstats plugin's hourly view refresh.
* PER AIRFRAME AND PER HOUR OF DAY -> ``mv_site_aircraft`` (one row per server and slot, with the
  playtime and takeoff sums) and ``mv_site_hours`` (one row per server, ISO weekday and UTC hour,
  carrying the flight seconds and the session-hours that fall in that hour). The hourly rows are
  what the panel draws one bar per hour from; the view keeps the plain 24 × 7 grid so the peak hour
  and the busiest weekday are read from the same rows the panel draws. The airframes' SESSION count
  is the one figure those views do not carry, so it is summed from ``mv_statistics``' ``usage``
  (the plugin's own count of ``statistics`` rows at the slot grain).
* THE SERVER BOARD -> ``mv_serverstats`` (all-time per server). WEEKLY ACTIVITY ->
  ``mv_site_activity``. Both are refreshed by the userstats plugin's hourly view refresh, so a page
  read never aggregates the raw statistics join.
* SQUADRON MEMBERSHIP -> the site's pilot set is a scoped DISTINCT over ``mv_site_pilots`` (the same
  join, already reduced to one row per server and pilot), so a squadron's member count never scans
  ``statistics``.
* CARRIER QUALIFICATIONS -> ``plugins/greenieboard``'s ``traps`` table (one row per LSO-graded
  pass), joined to ``missions`` for the site scope like every other read. The grade vocabulary and a
  grade's points are the plugin's ``const.GRADES``; the floor that keeps three lucky passes off the
  top of the board, the badge thresholds and the sheet size bound are declared HERE. A database
  without that plugin's table answers "no carrier data" (``None``/``False``), never an error.
* A PILOT'S PROGRESS -> ``missionstats``, the event stream. A sortie cannot be read from
  ``statistics``: one slot row can hold two takeoff/landing pairs, and a row that never left the
  ramp is not a flight. :func:`pilot_progress` reconstructs the flights with
  ``plugins.missionstats.aar.reconstruct_sorties`` — the function the AAR PDF is built from — so the
  page and the downloadable report count the same thing, and answers ``None`` (no panel) when that
  plugin's table is absent. ``statistics`` still answers every other figure on the page.
* SORTIE STARTS -> ``mv_site_air_starts``, the missionstats plugin's hourly aggregate of the event
  stream at one row per (server, pilot, ISO week). It answers both the site-wide air starts per week
  and the per-pilot sorties figure of the all-time board, so neither page request scans the event
  table. A BOUNDED-period board keeps the raw aggregate over ``missionstats`` (:func:`_starts_cte`),
  because a week grain cannot answer a period that starts mid-week. An install without the view
  falls back to the same raw statement, and an install without ``missionstats`` reports
  ``None`` — the takeoff sum alone, which the page states.

SORTIE, SESSION, FLIGHT — THREE DIFFERENT THINGS, AND ONE WORD FOR EACH. A SORTIE is one flight: it
starts when the aircraft is airborne — a takeoff, or a birth with no airbase behind it (an air start,
:func:`_start_predicate`) — and it ends however it ends: landed, lost, or left unfinished. A SESSION
is one ``statistics`` row: a seat taken until it is left, and one session can hold several flights,
so a session count is NOT a sortie count and never stands in for one. Where the event stream exists a
per-pilot sortie count is the HIGHER of the takeoff sum and the stream's own start count (never
lower: a period the plugin does not cover keeps the ``statistics`` figure), while a site-wide count
ADDS the stream's air starts to the takeoffs, because no flight is in both. Without the plugin a
sortie figure is the takeoff sum, and the page states that instead of implying a flight count it
cannot make.

TRUESKILL IS NOT SITE-SCOPED. ``trueskill`` holds one row per player UCID and carries no server
column, so a rating is a function of the player's global record and is identical on every site.
:func:`squadrons` takes the site for uniformity and uses it to decide WHICH squadrons it reports (a
member must have flown on the site's servers), but the rating value itself is not filtered by it.
:func:`pilot_profile` reads the requested UCID's own rating the same way and reports ``None`` when
the competitive plugin's table is absent (``_table_exists`` — the same probe the squadron rating
uses), so a site without the plugin renders no rating at all instead of an empty one. That is
stated in the docstring rather than expressed as a filter that silently does nothing. The rating's
RECORDED UPDATES come from ``trueskill`` UNION ``trueskill_hist`` (the plugin's own read,
``plugins/competitive/reports.py``, class ``History``), ordered by time, and are downsampled to
:data:`PILOT_RATING_POINTS` points so a player with thousands of updates draws a bounded path.

PAGE CAPS LIVE HERE, NOT IN THE CALLER: a leaderboard page is :data:`LEADERBOARD_PAGE_SIZE` rows,
a pilot search :data:`SEARCH_PAGE_SIZE`. Both take an ``offset`` only.

READ-ONLY: there is no INSERT, UPDATE or DELETE in this module.

The statements that carry no server filter are the ``to_regclass`` probes (a table exists per
DATABASE, not per site) and the competitive plugin's rating reads, which have no server column — they
are declared in :data:`EXEMPT_STATEMENTS` so the ratchet test can name them instead of skipping them.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import math
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)

#: The server-detail rules (:data:`LIMIT_FLAGS`, the settings/advanced readers, the join address, the
#: seat count and the restart countdown) live in the console's read-model package so the one-server
#: ``/api/v1`` read answers them from the SAME declarations; this module only delegates to them.
from .readmodels.servers import (LIMIT_FLAGS, client_limits as _shared_limits,
                                 max_player_slots as _shared_max_players,
                                 restart_seconds as _shared_restart_seconds,
                                 server_address as _shared_address,
                                 server_advanced as _shared_advanced,
                                 server_settings as _shared_settings)  # noqa: E402

#: The running mission's weather figures are shaped in the read-model package so this page and the
#: one-server ``/api/v1`` live read answer the SAME dict for one mission; this module only calls it.
#: ``FOG_TIMEOUT`` is the same package's bound on the live ``getFog`` reading, re-exported here under
#: its own name so this module's call sites read unchanged.
from .readmodels import FOG_TIMEOUT  # noqa: E402,F401
from .readmodels.weather import weather_payload as _weather_payload  # noqa: E402

__all__ = [
    "SERVER_FILTER",
    "EXEMPT_STATEMENTS",
    "LIVE_READ_TTL",
    "LIVE_STALE_TTL",
    "FOG_TIMEOUT",
    "EXTENSIONS_TIMEOUT",
    "BLOCK_READY",
    "BLOCK_FAILED",
    "BLOCK_EMPTY",
    "LIMIT_FLAGS",
    "SCHEDULE_READY",
    "SCHEDULE_ABSENT",
    "SCHEDULE_FAILED",
    "SCHEDULE_TRIVIAL",
    "live_read",
    "remember_live_read",
    "prefetch_live",
    "forget_live_reads",
    "server_list",
    "server_detail",
    "fleet_live",
    "LEADERBOARD_PAGE_SIZE",
    "SEARCH_PAGE_SIZE",
    "PILOT_RECENT_SESSIONS",
    "PILOT_RATING_POINTS",
    "LEADERBOARD_METRICS",
    "METRIC_LABELS",
    "METRIC_SQL",
    "COLUMN_SQL",
    "LEADERBOARD_COLUMNS",
    "SORT_KEYS",
    "SORT_DIRECTIONS",
    "DEFAULT_SORT_DIRECTION",
    "ACTIVITY_WINDOWS",
    "DEFAULT_ACTIVITY_WINDOW",
    "BOARD_WINDOW_LABEL",
    "AIRCRAFT_ROWS",
    "community_totals",
    "activity_over_time",
    "OVERVIEW_CACHE_SIZE",
    "OVERVIEW_TTLS",
    "forget_overview_reads",
    "top_aircraft",
    "hours_of_day",
    "leaderboard",
    "pilot_profile",
    "pilot_statistics",
    "pilot_search",
    "squadrons",
    "squadron_detail",
    "server_board",
    "my_statistics",
    "PROGRESS_BUCKETS",
    "PROGRESS_CACHE_TTL",
    "PROGRESS_CACHE_SIZE",
    "pilot_progress",
    "forget_progress_reads",
    "pilot_standing",
    "STANDING_CACHE_TTL",
    "STANDING_CACHE_SIZE",
    "forget_standing_reads",
    "my_ucids",
    "STANDING_FLOOR",
    "STANDING_BANDS",
    "CARRIER_TABLE",
    "CARRIER_RANK_FLOOR",
    "CARRIER_BOARD_ROWS",
    "CARRIER_BOARD_TRAPS",
    "CARRIER_TRAP_PAGE_SIZE",
    "CARRIER_SHEET_MAX_BYTES",
    "CARRIER_ACHIEVEMENTS",
    "carrier_available",
    "carrier_board",
    "carrier_record",
    "trap_sheet",
    "REPLAYS_TABLE",
    "REPLAY_PAGE_SIZE",
    "replay_recordings",
    "replay_recording",
    "replay_aircraft",
    "replay_pilot_names",
]

#: The one substring every scoped statement carries — the ratchet's assertion, and the shape a new
#: function copies. The alias before it is the statement's own (``m.``, ``ms.``).
SERVER_FILTER = "server_name = ANY(%(servers)s::text[])"

#: A public function's statement that legitimately carries no site filter, with the reason the
#: ratchet reports instead of failing. Keyed by function name, then by a substring of the statement.
#: Why an application statement carries no server filter: a squadron is not a server's figure, and
#: the squadron it belongs to is resolved through :func:`squadron_detail` — ``None`` for one this site
#: does not carry — before any of these run.
SQUADRON_APPLICATION_REASON = (
    "a squadron application belongs to a squadron and a pilot, not to a server: the squadron is "
    "resolved through squadron_detail, which answers None for a squadron this site does not carry")

EXEMPT_STATEMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "squadrons": (("to_regclass",
                   "a catalog probe: a table exists per database, not per site"),),
    "squadron_application_mine": (("FROM squadron_applications", SQUADRON_APPLICATION_REASON),),
    "squadron_command": (("FROM squadrons", SQUADRON_APPLICATION_REASON),),
    "squadron_commanders_ucids": (("FROM squadrons", SQUADRON_APPLICATION_REASON),),
    "discord_id_for_ucid": (("FROM players", SQUADRON_APPLICATION_REASON),),
    "player_name": (("FROM players",
                     "a pilot's name is a players row, not a server's figure: it is read to say "
                     "who applied to a squadron"),),
    "squadron_application_inbox": (("FROM squadron_applications", SQUADRON_APPLICATION_REASON),),
    "squadrons_commanded": (("FROM squadrons", SQUADRON_APPLICATION_REASON),),
    "apply_to_squadron": (("INSERT INTO squadron_applications", SQUADRON_APPLICATION_REASON),),
    "withdraw_application": (("UPDATE squadron_applications", SQUADRON_APPLICATION_REASON),),
    "decide_application": (("UPDATE squadron_applications", SQUADRON_APPLICATION_REASON),),
    "squadron_detail": (("to_regclass",
                         "a catalog probe: a table exists per database, not per site"),),
    "pilot_profile": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
        ("FROM trueskill",
         "the competitive plugin's rating has no server column: one rating per pilot, the same on "
         "every site"),
    ),
    "my_statistics": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
        ("FROM trueskill",
         "the competitive plugin's rating has no server column: one rating per pilot, the same on "
         "every site"),
    ),
    "pilot_progress": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "community_totals": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "activity_over_time": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "pilot_standing": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "leaderboard": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "carrier_available": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "carrier_board": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "carrier_record": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "trap_sheet": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "replay_recordings": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "replay_recording": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "replay_aircraft": (
        ("to_regclass", "a catalog probe: a table exists per database, not per site"),
    ),
    "replay_pilot_names": (
        ("to_regclass",
         "a catalog probe: a table exists per database, not per site"),
        ("FROM players",
         "a pilot's names are players rows, not a server's figure: the UCIDs are the reader's own, "
         "and my_ucids already narrowed them to the pilots who flew on this site's servers"),
    ),
}

#: Page caps. A caller may ask for a page index, never a page size.
LEADERBOARD_PAGE_SIZE = 50
SEARCH_PAGE_SIZE = 20

#: The number of recent sessions a pilot profile lists (``plugins.mission.actions`` uses the same
#: number for its statistics tab).
PILOT_RECENT_SESSIONS = 10

#: How many recorded rating updates a pilot's trend draws. The series is downsampled to this many
#: points — the first and the newest always kept — so a player with thousands of updates renders a
#: bounded path rather than one vertex per row.
PILOT_RATING_POINTS = 60

#: How many campaigns a pilot's own page lists: the campaigns bound to the site's servers in which
#: the pilot holds credits or a badge, newest first.
PILOT_CAMPAIGN_ROWS = 20

#: The leaderboard metrics, in the order ``plugins/userstats/reports/highscore.json`` shows them,
#: with the display name each ``HighscoreElement`` is titled with.
METRIC_LABELS: dict[str, str] = {
    "playtime": "Longest Playtimes",
    "air_targets": "Air Targets",
    "ships": "Ships",
    "air_defence": "Air Defence",
    "ground_targets": "Ground Targets",
    "kd_ratio": "KD-Ratio",
    "pvp_kd_ratio": "PvP-KD-Ratio",
}
LEADERBOARD_METRICS: tuple[str, ...] = tuple(METRIC_LABELS)

#: The activity windows the page offers, in days; ``None`` is the whole history.
ACTIVITY_WINDOWS: dict[str, int | None] = {"30d": 30, "90d": 90, "1y": 365, "all": None}
DEFAULT_ACTIVITY_WINDOW = "30d"

#: The window the server board reports playtime and sorties over. ``mv_serverstats`` is all-time,
#: so the board's own label says so instead of claiming a trailing window it does not read.
BOARD_WINDOW_LABEL = "all time"

#: How many airframes the "most flown" panel lists.
AIRCRAFT_ROWS = 5

#: The statuses a server's process is UP in (the same vocabulary the dashboard reads).
ONLINE_STATUSES = frozenset({"running", "paused", "loading"})


# --------------------------------------------------------------------------- lanes and figures

#: ``{p}`` is the column prefix of the table the metrics are computed on and ``{play}`` its playtime
#: expression in SECONDS. Defined once so the view branch and the raw branch cannot drift.
METRIC_SQL: dict[str, str] = {
    "playtime": "SUM({play})",
    "air_targets": "SUM({p}kills_planes + {p}kills_helicopters)",
    "ships": "SUM({p}kills_ships)",
    "air_defence": "SUM({p}kills_sams)",
    "ground_targets": "SUM({p}kills_ground)",
    "kd_ratio": ("CASE WHEN SUM({p}deaths_planes + {p}deaths_helicopters + {p}deaths_ships"
                 " + {p}deaths_sams + {p}deaths_ground) = 0 THEN SUM({p}kills)"
                 " ELSE SUM({p}kills::DECIMAL) / SUM(({p}deaths_planes + {p}deaths_helicopters"
                 " + {p}deaths_ships + {p}deaths_sams + {p}deaths_ground)::DECIMAL) END"),
    "pvp_kd_ratio": ("CASE WHEN SUM({p}deaths_pvp) = 0 THEN SUM({p}pvp)"
                     " ELSE SUM({p}pvp::DECIMAL) / SUM({p}deaths_pvp::DECIMAL) END"),
}

#: The count columns a leaderboard row prints beside its metric. ``sorties`` is a FLIGHT count
#: (:data:`_start_predicate`): the recorded takeoffs, raised to the event stream's own start count
#: when the ``missionstats`` plugin is loaded, so a flight that began in the air is counted too.
_COUNT_SQL: dict[str, str] = {
    "sorties": "SUM({p}takeoffs)",
    "landings": "SUM({p}landings)",
    "kills": "SUM({p}kills)",
    "pvp": "SUM({p}pvp)",
    "crashes": "SUM({p}crashes)",
    "ejections": "SUM({p}ejections)",
}

#: Every figure a leaderboard row carries, by its column key: the metrics plus the count columns.
COLUMN_SQL: dict[str, str] = {**METRIC_SQL, **_COUNT_SQL}

#: The columns a row prints, in reading order. ``takeoffs`` is not one of them: it is the base of
#: the ``sorties`` column, so printing both would show the same number twice.
LEADERBOARD_COLUMNS: tuple[str, ...] = ("playtime", "sorties", "landings", "kills",
                                        "pvp", "crashes", "ejections")

#: The sort keys a reader may name in the URL: one per figure plus the pilot's name.
SORT_KEYS: frozenset[str] = frozenset({*COLUMN_SQL, "name"})

#: The direction a column sorts in when the address names none; every other column descends.
DEFAULT_SORT_DIRECTION: dict[str, str] = {"name": "asc"}

#: The directions a reader may name, mapped to the SQL keyword — never interpolated from the query.
SORT_DIRECTIONS: dict[str, str] = {"asc": "ASC", "desc": "DESC"}

#: The raw playtime expression: a session still open is counted up to now, as every statistics read
#: in the bot does (``plugins/monitoring/stats_read.py``).
_RAW_PLAY = "EXTRACT(EPOCH FROM (COALESCE(s.hop_off, (NOW() AT TIME ZONE 'utc')) - s.hop_on))"

#: ``(prefix, playtime expression)`` per branch.
_METRIC_VIEW = ("ms.", "ms.playtime")
_METRIC_RAW = ("s.", _RAW_PLAY)


def _start_predicate(prefix: str = "") -> str:
    """The SQL predicate that marks ONE sortie start on the event stream, columns *prefix*-qualified.

    A sortie starts at a takeoff, or at a birth with no airbase behind it — DCS reports a pilot who
    spawned in the air without a place, which is the air start ``plugins.missionstats.aar`` reads.
    A birth ON an airbase is a pilot sitting in the slot, not a flight.
    """
    return (f"({prefix}event = 'S_EVENT_TAKEOFF' OR ({prefix}event = 'S_EVENT_BIRTH' "
            f"AND COALESCE({prefix}place, '') = ''))")


def _start_period_clause(period: str) -> str:
    """The bot's own period clause in its ``missionstats`` form, qualified for a ``missions`` join.

    ``plugins.userstats.filter.MissionStatisticsFilter`` names the bare column ``time``; this
    qualifies it for the statement it is pasted into. Only the lowercase column name matches, so
    ``AT TIME ZONE`` is untouched.
    """
    from plugins.userstats.filter import MissionStatisticsFilter

    return re.sub(r"\btime\b", "mst.time", MissionStatisticsFilter(period).filter(None))  # type: ignore[arg-type]


def _metric(key: str, branch: tuple[str, str], starts: bool = False) -> str:
    """The SQL expression for the figure *key* on *branch*, with the placeholders filled.

    ``sorties`` is a flight count, so it is the takeoff sum RAISED to the event stream's start
    count (:data:`_start_predicate`) when *starts* says the statement joins it: a pilot who spawned
    in the air never took off, and the takeoff sum alone would lose that flight. ``GREATEST`` rather
    than a sum, because the two sources overlap — every takeoff is also an event — and a period the
    event table does not cover must not lower the count the ``statistics`` rows already state.
    """
    prefix, play = branch
    expression = COLUMN_SQL[key].format(p=prefix, play=play)
    if key == "sorties" and starts:
        return f"GREATEST({expression}, COALESCE(MAX(st.air_starts), 0))"
    return expression


# --------------------------------------------------------------------------- helpers

def _server_list(site: Any) -> list[str]:
    """The site's server names as a sorted list, or :class:`ValueError` for anything else.

    THE SCOPE GUARD. A read with no resolved site would compare against no array at all and show
    every group's pilots; refusing here makes that a programming error rather than a quiet leak.
    """
    servers = getattr(site, "servers", None)
    if servers is None or isinstance(servers, (str, bytes)) or not isinstance(
            servers, (frozenset, set, tuple, list)):
        raise ValueError("a resolved site (with its server set) is required for a site read")
    return sorted({str(name) for name in servers if str(name).strip()})


def _params(site: Any, **extra: Any) -> dict[str, Any]:
    """The bound parameters of a scoped statement: the site's servers plus *extra*."""
    return {"servers": _server_list(site), **extra}


def _number(value: Any) -> int | float:
    """A database figure as a JSON number — ``Decimal`` never escapes this module."""
    if value is None:
        return 0
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _stamp(value: Any) -> Any:
    """A date/time column as an ISO string; every other value unchanged."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _plain(rows: list[dict]) -> list[dict]:
    """Rows with their date/time columns rendered as ISO strings."""
    return [{key: _stamp(value) for key, value in row.items()} for row in rows]


def _offset(value: Any) -> int:
    """A page offset as a non-negative int; anything unreadable is the first page."""
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


async def _fetch_all(conn: Any, statement: str, params: Any) -> list[dict]:
    """Every row of *statement* as a plain dict (no driver row object leaves this module)."""
    from psycopg.rows import dict_row

    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(statement, params)
        return [dict(row) async for row in cursor]


async def _fetch_one(conn: Any, statement: str, params: Any) -> dict:
    """The first row of *statement* as a dict, or ``{}`` when it answered none."""
    rows = await _fetch_all(conn, statement, params)
    return rows[0] if rows else {}


# --------------------------------------------------------------------------- overview cache

#: The most overview answers kept at once. One key is one read over one site's server set, so the
#: cap covers a site with a picker on every server plus a fleet of sites; it does not grow with the
#: roster the way a per-pilot cache would.
OVERVIEW_CACHE_SIZE = 128

#: How long one overview answer stands, in seconds, PER READ — the window that read's figure can be
#: stale by. Every one of them is summed from an hourly aggregate the plugins refresh (or from the
#: event stream), so the window is chosen from how live the FIGURE on the page is, not from how
#: often the source moves:
#:
#: * ``sortie_air_starts`` — 60 s. It feeds the hero's sorties figure and the weekly bars, and it is
#:   the series a just-landed flight lands in; a minute bounds how long that flight is missing.
#: * ``community_totals`` — 60 s. The live band states its ``active_this_week`` and the hero its
#:   hours; the same window as the air-start series keeps the hero's sorties count and the weekly
#:   bars from disagreeing at a window boundary.
#: * ``activity_over_time`` — 60 s, for the same reason: it is the other side of that pair.
#: * ``board_figures`` — 60 s. The historical half of the fleet board (all-time playtime and
#:   sessions, ``mv_serverstats``); the LIVE half (state, players in slots, mission, clocks) is read
#:   per call from the process registry and is never cached, so ``servers_up``/``pilots_flying``
#:   cannot lie.
#: * ``leaderboard`` — 120 s. An all-time ranking off ``mv_site_pilot_totals``; it states a top-N and
#:   no live figure, so two minutes costs a visitor nothing.
#: * ``squadrons`` — 120 s. Campaign points move at mission end and a squadron's roster moves when an
#:   operator edits it, neither of which is a per-second figure.
#: * ``top_aircraft`` — 300 s. An all-time ranking on the hourly ``mv_site_aircraft``.
#: * ``hours_of_day`` — 300 s. The hourly histogram; five minutes cannot state an hour the aggregate
#:   does not hold yet.
OVERVIEW_TTLS: dict[str, float] = {
    "sortie_air_starts": 60.0,
    "community_totals": 60.0,
    "activity_over_time": 60.0,
    "board_figures": 60.0,
    "leaderboard": 120.0,
    "squadrons": 120.0,
    "top_aircraft": 300.0,
    "hours_of_day": 300.0,
}

#: one cached overview answer per key: ``(monotonic stamp of the read's START, the TTL it was stored
#: under, the pool the answer came from, payload)``. The entry holds its pool, so the pool's ``id``
#: in the key cannot be handed to another pool while the entry stands.
_overview_cache: dict[tuple[Any, ...], tuple[float, float, Any, Any]] = {}
#: the build in flight per key, so views arriving together share one read instead of one each.
_overview_building: dict[tuple[Any, ...], Any] = {}


def _overview_clock() -> float:
    """The clock the overview cache measures its windows against (the suite's own seam)."""
    return time.monotonic()


def _overview_key(name: str, site: Any, pool: Any, extra: tuple[Any, ...] = ()) -> tuple[Any, ...]:
    """The cache key of one overview answer: the read, the database, the site, its servers, *extra*.

    Everything an answer depends on is in it. The DATABASE is in it because a site's figures are a
    database's own: two installations can name the same site and servers and must never share an
    entry. It is the pool's ``id`` rather than the pool itself, because a pool need not be
    hashable; the entry keeps the pool alive, so that id cannot be reused while it stands. The
    server set is in it because every statement binds those names, and *extra* carries the
    arguments that select a different answer from the same servers (a window, a metric, a page, the
    air-start series handed in).
    """
    return (name,
            str(getattr(site, "key", "") or getattr(site, "name", "") or ""),
            tuple(_server_list(site)),
            tuple(extra),
            id(pool))


def _starts_fingerprint(air_starts: dict[str, int] | None) -> tuple[Any, ...]:
    """The cache-key part of an air-start series handed to a read: ``None`` or the series itself."""
    return ("none",) if air_starts is None else tuple(sorted(air_starts.items()))


def _copy_overview(payload: Any) -> Any:
    """A caller's own copy of a cached answer: mutating it never changes a later answer."""
    return copy.deepcopy(payload)


def _remember_overview(key: tuple[Any, ...], started: float, ttl: float, pool: Any,
                       payload: Any) -> None:
    """File *payload* as *key*'s answer, dropping the oldest entry once the cache is over its cap."""
    _overview_cache[key] = (started, ttl, pool, payload)
    while len(_overview_cache) > OVERVIEW_CACHE_SIZE:
        oldest = min(_overview_cache, key=lambda entry: _overview_cache[entry][0])
        _overview_cache.pop(oldest, None)


async def _build_overview(key: tuple[Any, ...], pool: Any, ttl: float, factory: Any) -> Any:
    """Run one overview read for *key* and cache what it answered.

    The stamp is taken when the read STARTS, so a slow read keeps its whole window after it lands
    instead of answering stale the moment it does. A read that raises caches nothing and leaves the
    key empty, so the next view retries it.
    """
    started = _overview_clock()
    try:
        answer = await factory()
    finally:
        _overview_building.pop(key, None)
    _remember_overview(key, started, ttl, pool, answer)
    return answer


async def _overview_answer(name: str, site: Any, pool: Any, factory: Any,
                           extra: tuple[Any, ...] = ()) -> Any:
    """*factory*' answer, from the cache of the read *name* when one stands, else built and cached.

    The TTL is :data:`OVERVIEW_TTLS`' window for that read. Views arriving together share the build
    already in flight rather than each running the read, and every caller receives its own copy.
    """
    ttl = OVERVIEW_TTLS[name]
    key = _overview_key(name, site, pool, extra)
    entry = _overview_cache.get(key)
    if entry is not None and _overview_clock() - entry[0] < entry[1]:
        return _copy_overview(entry[3])
    build = _overview_building.get(key)
    if build is None or build.done():
        build = asyncio.ensure_future(_build_overview(key, pool, ttl, factory))
        _overview_building[key] = build
    # shielded: a view that goes away does not cancel the build the others are waiting on
    return _copy_overview(await asyncio.shield(build))


def forget_overview_reads() -> None:
    """Empty the overview cache (the suite's own entry point; a live process never needs it)."""
    _overview_cache.clear()
    _overview_building.clear()


# --------------------------------------------------------------------------- community totals

#: The Monday of the current ISO week as a DATE — the unit ``mv_site_pilots`` stores its weeks in,
#: and of the week before it.
_THIS_WEEK = "(DATE_TRUNC('week', NOW() AT TIME ZONE 'utc'))::date"
_LAST_WEEK = "(DATE_TRUNC('week', NOW() AT TIME ZONE 'utc') - INTERVAL '1 week')::date"

#: The pilot figures collapse the (server, pilot) grain in ONE pass first, so each figure is a plain
#: COUNT over a set of pilots and no DISTINCT aggregate sorts the whole view per request.
_COMMUNITY_SQL = f"""
WITH activity AS (
    SELECT COALESCE(SUM(closed_playtime), 0) AS closed_playtime,
           COALESCE(SUM(closed_sessions), 0) AS closed_sessions,
           COALESCE(SUM(takeoffs), 0) AS takeoffs
      FROM mv_site_activity
     WHERE {SERVER_FILTER}
), pilots AS (
    SELECT COUNT(*) AS known_pilots,
           COUNT(*) FILTER (WHERE active_this_week) AS active_this_week,
           COUNT(*) FILTER (WHERE active_last_week) AS active_last_week
      FROM (SELECT player_ucid,
                   BOOL_OR(last_week = {_THIS_WEEK}) AS active_this_week,
                   BOOL_OR(last_week = {_LAST_WEEK}
                           OR prev_week = {_LAST_WEEK}) AS active_last_week
              FROM mv_site_pilots
             WHERE {SERVER_FILTER}
             GROUP BY player_ucid) per_pilot
), missions AS (
    SELECT COALESCE(SUM(missions), 0) AS missions_flown
      FROM mv_site_missions
     WHERE {SERVER_FILTER}
)
SELECT pilots.known_pilots AS known_pilots,
       COALESCE(ROUND(activity.closed_playtime), 0)::bigint AS total_playtime,
       COALESCE(ROUND(activity.closed_playtime / NULLIF(activity.closed_sessions, 0)), 0)::bigint
           AS avg_session,
       activity.closed_sessions::bigint AS sessions,
       activity.takeoffs::bigint AS sorties,
       missions.missions_flown AS missions_flown,
       pilots.active_this_week AS active_this_week,
       pilots.active_last_week AS active_last_week
  FROM activity, pilots, missions
"""


async def community_totals(site: Any, pool: Any, air_starts: dict[str, int] | None = None) -> dict:
    """The community's headline figures over the site's servers, off the hourly aggregates.

    Definitions, the bot's own (``plugins/monitoring/stats_read.py``): ``known_pilots`` is a
    DISTINCT count of the pilots with a session on the site, ``total_playtime`` and ``avg_session``
    are seconds over the CLOSED sessions, ``sorties`` is every flight the week series counts
    (:func:`activity_over_time`): the recorded takeoffs PLUS the air starts the event stream saw —
    no flight is in both, and a site without that stream answers the takeoffs alone and says so
    (``air_starts`` False). ``missions_flown`` is the distinct missions, and
    ``active_this_week``/``active_last_week`` are DISTINCT pilots in the current and previous ISO
    week. ``active_change`` is the difference in pilots between the two weeks, computed here from
    those two figures.

    ``air_starts`` is :func:`sortie_air_starts`' answer when the caller already has it (the overview
    runs it once for the weekly panel too); ``None`` reads it here.

    WHICH AGGREGATE ANSWERS WHICH FIGURE. ``total_playtime``, ``avg_session``, ``sessions`` and
    ``sorties`` are sums over ``mv_site_activity``; ``known_pilots``, ``active_this_week`` and
    ``active_last_week`` read ``mv_site_pilots`` (one row per pilot per server, carrying the two most
    recent ISO weeks the pilot was active there — the only two weeks the figures ask about);
    ``missions_flown`` reads ``mv_site_missions``. No figure falls back to a direct query: the raw
    ``statistics`` JOIN ``missions`` is not read at all, which is what keeps this off the page's
    critical path.

    THE ANSWER IS CACHED for :data:`OVERVIEW_TTLS`' window of this read, per (database, site, server
    set) and the air-start series it was given: the hourly aggregates behind it do not move between
    two views of the same minute. Views arriving together share the build in flight, and every
    caller receives its own copy; a read that RAISES is not cached, so the next view retries it.
    """
    return await _overview_answer("community_totals", site, pool,
                                  lambda: _read_community_totals(site, pool, air_starts),
                                  extra=_starts_fingerprint(air_starts))


async def _read_community_totals(site: Any, pool: Any,
                                 air_starts: dict[str, int] | None = None) -> dict:
    """The community totals read itself: one statement plus the air-start series it adds."""
    async with pool.connection() as conn:
        row = await _fetch_one(conn, _COMMUNITY_SQL, _params(site))
    if air_starts is None:
        air_starts = await sortie_air_starts(site, pool)
    this_week = _number(row.get("active_this_week"))
    last_week = _number(row.get("active_last_week"))
    return {
        "known_pilots": _number(row.get("known_pilots")),
        "total_playtime": _number(row.get("total_playtime")),
        "avg_session": _number(row.get("avg_session")),
        "sessions": _number(row.get("sessions")),
        "sorties": _number(row.get("sorties")) + sum((air_starts or {}).values()),
        "air_starts": air_starts is not None,
        "missions_flown": _number(row.get("missions_flown")),
        "active_this_week": this_week,
        "active_last_week": last_week,
        "active_change": this_week - last_week,
    }


# --------------------------------------------------------------------------- activity over time

_ACTIVITY_SQL = f"""
SELECT TO_CHAR(week_start, 'IYYY-"W"IW') AS week,
       COALESCE(SUM(playtime), 0)::bigint AS playtime,
       COALESCE(SUM(pilots), 0)::bigint AS pilots,
       COALESCE(SUM(takeoffs), 0)::bigint AS sorties
  FROM mv_site_activity
 WHERE {SERVER_FILTER}
   {{window}}
 GROUP BY 1
 ORDER BY 1
"""

#: The site's air starts per ISO week, straight from the event stream (:func:`_start_predicate`).
#: ``mv_site_activity`` carries the takeoffs of the sessions a week STARTED; an air start produces
#: none, so the two are ADDED and no flight is counted twice. The label matches
#: :data:`_ACTIVITY_SQL`'s, so the two series merge as they are.
_AIR_START_WEEKS_SQL = f"""
SELECT TO_CHAR(DATE_TRUNC('week', mst.time), 'IYYY-"W"IW') AS week,
       COUNT(*)::bigint AS air_starts
  FROM missionstats mst
  JOIN missions msm ON msm.id = mst.mission_id
 WHERE msm.{SERVER_FILTER}
   AND {_start_predicate('mst.')}
 GROUP BY 1
"""


#: The same series from ``mv_site_air_starts`` — the missionstats plugin's hourly aggregate, one row
#: per server, pilot and ISO week. ``starts`` is already the stream's own start count
#: (:func:`_start_predicate`), so the read only sums the site's servers. The label matches
#: :data:`_ACTIVITY_SQL`'s, so the two series merge as they are.
_AIR_START_WEEKS_VIEW_SQL = f"""
SELECT TO_CHAR(week_start, 'IYYY-"W"IW') AS week,
       COALESCE(SUM(starts), 0)::bigint AS air_starts
  FROM mv_site_air_starts
 WHERE {SERVER_FILTER}
 GROUP BY 1
"""


async def sortie_air_starts(site: Any, pool: Any) -> dict[str, int] | None:
    """Air starts per ISO week over the site's servers, or ``None`` without the event stream.

    ``mv_site_air_starts`` answers the series when the missionstats plugin's aggregate is there —
    it is that plugin's hourly sum over the event stream, so the page read sums a week grain
    instead of scanning ``missionstats``. Without the view the same figure is aggregated from the
    raw ``missionstats`` JOIN ``missions``. ``None`` is the install-level fact the pages read:
    without ``missionstats`` no air start can be seen, so every site-wide sortie figure is a
    takeoff count and the page says so.

    THE ANSWER IS CACHED for :data:`OVERVIEW_TTLS`' window of this read, per (database, site, server
    set): it is the series a just-landed flight lands in, so the window is the minute that bounds
    how long the flight is missing. A read that RAISES is not cached.
    """
    return await _overview_answer("sortie_air_starts", site, pool,
                                  lambda: _read_sortie_air_starts(site, pool))


async def _read_sortie_air_starts(site: Any, pool: Any) -> dict[str, int] | None:
    """The air-start series read itself: the view when it is there, else the raw event stream."""
    async with pool.connection() as conn:
        if not await _table_exists(conn, "missionstats"):
            return None
        if await _table_exists(conn, "mv_site_air_starts"):
            rows = await _fetch_all(conn, _AIR_START_WEEKS_VIEW_SQL, _params(site))
        else:
            rows = await _fetch_all(conn, _AIR_START_WEEKS_SQL, _params(site))
    found: dict[str, int] = {}
    for row in rows:
        label = str(row.get("week") or "").strip()
        if label:
            found[label] = found.get(label, 0) + int(_number(row.get("air_starts")))
    return found


def _week_start(value: datetime) -> datetime:
    """The Monday 00:00 UTC of the ISO week *value* falls in."""
    day = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return (day - timedelta(days=day.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def _week_of(value: datetime) -> str:
    """The ISO week label (``2026-W42``) of *value*."""
    year, week, _ = value.isocalendar()
    return f"{year}-W{week:02d}"


def _week_start_of_label(label: str) -> datetime | None:
    """The Monday of an ISO week label, or ``None`` for a label that does not parse."""
    try:
        return datetime.strptime(f"{label}-1", "%G-W%V-%u").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _zero_filled(rows: list[dict], window: str, now: datetime) -> list[dict]:
    """One entry per ISO week of the window, in order, with the weeks no row covers at zero."""
    found: dict[str, dict] = {}
    for row in rows:
        label = str(row.get("week") or "").strip()
        if not label:
            continue
        found[label] = {"week": label,
                        "playtime": _number(row.get("playtime")),
                        "pilots": _number(row.get("pilots")),
                        "sorties": _number(row.get("sorties"))}
    days = ACTIVITY_WINDOWS.get(window)
    if days is None:
        starts = [_week_start_of_label(label) for label in found]
        starts = [start for start in starts if start is not None]
        start = min(starts) if starts else _week_start(now)
    else:
        start = _week_start(now - timedelta(days=days))
    end = _week_start(now)
    weeks: list[dict] = []
    cursor = start
    while cursor <= end:
        label = _week_of(cursor)
        weeks.append(found.get(label, {"week": label, "playtime": 0, "pilots": 0, "sorties": 0}))
        cursor += timedelta(days=7)
    covered = {entry["week"] for entry in weeks}
    weeks.extend(entry for label, entry in found.items() if label not in covered)
    weeks.sort(key=lambda entry: entry["week"])
    return weeks


async def activity_over_time(site: Any, pool: Any, window: str = DEFAULT_ACTIVITY_WINDOW,
                             air_starts: dict[str, int] | None = None) -> dict:
    """Playtime, pilots and sorties per ISO week over the site's servers, zero-filled.

    *window* is one of :data:`ACTIVITY_WINDOWS` (``30d``, ``90d``, ``1y``, ``all``); any other value
    resolves to :data:`DEFAULT_ACTIVITY_WINDOW` and the answer states the window it served. A week
    with no session is present with ``playtime`` ``0``, ``pilots`` ``0`` and ``sorties`` ``0``,
    never missing.

    The buckets come from ``mv_site_activity`` (per server, per ISO week). ``pilots`` is the sum of
    each server's distinct pilots for the week, so a pilot who flew two of the site's servers in one
    week counts twice; the page draws playtime only. ``sorties`` is every flight: the recorded
    takeoffs PLUS the air starts of that week (:func:`sortie_air_starts`), the same measure
    :func:`community_totals` reports for the whole site, so the weekly bars and the headline figure
    cannot disagree. ``air_starts`` says whether the event stream was there to be counted — False
    means the bars are takeoffs alone. *air_starts* is that series when the caller already has it;
    ``None`` reads it here.

    THE ANSWER IS CACHED for :data:`OVERVIEW_TTLS`' window of this read, per (database, site, server
    set), the window and the air-start series handed in: it is the other side of
    :func:`community_totals`' sorties figure, so the two cannot state different flights for one
    render. A read that RAISES is not cached.
    """
    return await _overview_answer("activity_over_time", site, pool,
                                  lambda: _read_activity_over_time(site, pool, window, air_starts),
                                  extra=(str(window or "").strip().lower(),
                                         _starts_fingerprint(air_starts)))


async def _read_activity_over_time(site: Any, pool: Any, window: str = DEFAULT_ACTIVITY_WINDOW,
                                   air_starts: dict[str, int] | None = None) -> dict:
    """The weekly series read itself: one statement, zero-filled, plus the air starts it adds."""
    wanted = str(window or "").strip().lower()
    if wanted not in ACTIVITY_WINDOWS:
        wanted = DEFAULT_ACTIVITY_WINDOW
    days = ACTIVITY_WINDOWS[wanted]
    clause = ("AND week_start >= DATE_TRUNC('week', (NOW() AT TIME ZONE 'utc') "
              "- make_interval(days => %(days)s))::date"
              if days is not None else "")
    statement = _ACTIVITY_SQL.format(window=clause)
    params = _params(site)
    if days is not None:
        params["days"] = int(days)
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, statement, params)
    if air_starts is None:
        air_starts = await sortie_air_starts(site, pool)
    weeks = _zero_filled(rows, wanted, datetime.now(timezone.utc))
    for entry in weeks:
        entry["sorties"] += (air_starts or {}).get(entry["week"], 0)
    return {"window": wanted, "weeks": weeks, "air_starts": air_starts is not None}


# --------------------------------------------------------------------------- per airframe

#: One row per (server, slot) in ``mv_site_aircraft``; the site's servers collapse to one row per
#: airframe, which is what the panel ranks. It ranks on PLAYTIME only — the usage figure beside it is
#: a SESSION count, which that view does not carry.
_AIRCRAFT_SQL = f"""
SELECT slot,
       COALESCE(SUM(playtime), 0)::bigint AS playtime
  FROM mv_site_aircraft
 WHERE {SERVER_FILTER}
 GROUP BY slot
 ORDER BY 2 DESC NULLS LAST, 1
 LIMIT %(limit)s
"""

#: Sessions per airframe: one ``statistics`` row is one session, and ``mv_statistics`` already
#: carries that count as ``usage`` at the (server, pilot, slot, side, tail) grain, so summing it per
#: slot is the number of times that airframe was boarded on the site's servers.
_AIRCRAFT_SESSIONS_SQL = f"""
SELECT slot, COALESCE(SUM(usage), 0)::bigint AS sessions
  FROM mv_statistics
 WHERE {SERVER_FILTER}
 GROUP BY slot
"""


async def top_aircraft(site: Any, pool: Any, limit: int = AIRCRAFT_ROWS) -> dict:
    """The most-flown airframes of the site by PLAYTIME, with their session counts.

    Ranked on playtime (the panel's own scale), ties broken by the slot name, and capped at *limit*
    rows (:data:`AIRCRAFT_ROWS` by default). The ranked rows come from ``mv_site_aircraft`` — one row
    per server and slot — so the read aggregates the site's servers instead of walking
    ``statistics``. ``playtime`` is seconds; ``sessions`` is how many times the airframe was boarded
    (:data:`_AIRCRAFT_SESSIONS_SQL`), which is the module-usage figure the panel states — a sortie
    count would mean nothing here, since one session can hold several flights. A site with no
    recorded session answers no row rather than one at zero.

    THE ANSWER IS CACHED for :data:`OVERVIEW_TTLS`' window of this read, per (database, site, server
    set) and the row limit: an all-time ranking on the hourly aggregate cannot move between two
    views of the same five minutes. A read that RAISES is not cached.
    """
    wanted = _aircraft_limit(limit)
    return await _overview_answer("top_aircraft", site, pool,
                                  lambda: _read_top_aircraft(site, pool, wanted),
                                  extra=(wanted,))


def _aircraft_limit(value: Any) -> int:
    """The row limit the aircraft read serves: a positive int, :data:`AIRCRAFT_ROWS` if unreadable."""
    try:
        return max(int(value), 1)
    except (TypeError, ValueError):
        return AIRCRAFT_ROWS


async def _read_top_aircraft(site: Any, pool: Any, limit: int = AIRCRAFT_ROWS) -> dict:
    """The airframe ranking read itself: the ranked rows plus their session counts."""
    wanted = _aircraft_limit(limit)
    params = _params(site, limit=wanted)
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _AIRCRAFT_SQL, params)
        sessions = await _fetch_all(conn, _AIRCRAFT_SESSIONS_SQL, _params(site)) if rows else []
    used = {str(row.get("slot") or ""): _number(row.get("sessions")) for row in sessions}
    return {"limit": wanted,
            "rows": [{"slot": row.get("slot") or "",
                      "playtime": _number(row.get("playtime")),
                      "sessions": used.get(str(row.get("slot") or ""), 0)} for row in rows]}


# --------------------------------------------------------------------------- hour of day

#: The flight-time histogram: one row per (server, ISO weekday, UTC hour) in ``mv_site_hours``. The
#: two statements read the same rows from two angles — the panel draws the hours and states the
#: busiest weekday — so the peak hour and the weekday figure cannot come from different populations.
_HOURS_SQL = f"""
SELECT hour, COALESCE(SUM(seconds), 0)::bigint AS seconds,
       COALESCE(SUM(sessions), 0)::bigint AS sessions
  FROM mv_site_hours
 WHERE {SERVER_FILTER}
 GROUP BY hour
"""

_WEEKDAYS_SQL = f"""
SELECT dow, COALESCE(SUM(seconds), 0)::bigint AS seconds,
       COALESCE(SUM(sessions), 0)::bigint AS sessions
  FROM mv_site_hours
 WHERE {SERVER_FILTER}
 GROUP BY dow
"""

#: One bucket per UTC hour and one per ISO weekday; both are zero-filled so a quiet hour is a bar at
#: zero rather than a hole in the axis.
HOURS_PER_DAY = 24
DAYS_PER_WEEK = 7


async def hours_of_day(site: Any, pool: Any) -> dict:
    """Flight time by UTC hour of day and by ISO weekday, zero-filled over the site's servers.

    Both axes come from ``mv_site_hours`` (one row per server, ISO weekday and UTC hour), which
    splits each session's span across the hours it actually covered: ``seconds`` is the flight time
    that fell inside that hour and ``sessions`` how many session spans touched it. A session is never
    booked to the hour it started in. ``hours`` always holds :data:`HOURS_PER_DAY` entries
    (``0``…``23``) and ``weekdays`` :data:`DAYS_PER_WEEK` entries (``1`` = Monday … ``7`` = Sunday),
    each at zero when nothing was recorded, so the page draws a full axis and no caller divides by a
    missing maximum.

    THE ANSWER IS CACHED for :data:`OVERVIEW_TTLS`' window of this read, per (database, site, server
    set): it reads the hourly aggregate, so five minutes cannot state an hour the aggregate does
    not hold yet. A read that RAISES is not cached.
    """
    return await _overview_answer("hours_of_day", site, pool,
                                  lambda: _read_hours_of_day(site, pool))


async def _read_hours_of_day(site: Any, pool: Any) -> dict:
    """The histogram read itself: the hour buckets and the weekday buckets, both zero-filled."""
    async with pool.connection() as conn:
        hours = {_number(row.get("hour")): (_number(row.get("seconds")), _number(row.get("sessions")))
                 for row in await _fetch_all(conn, _HOURS_SQL, _params(site))}
        weekdays = {_number(row.get("dow")): (_number(row.get("seconds")), _number(row.get("sessions")))
                    for row in await _fetch_all(conn, _WEEKDAYS_SQL, _params(site))}
    return {
        "hours": [{"hour": hour, "seconds": hours.get(hour, (0, 0))[0],
                   "sessions": hours.get(hour, (0, 0))[1]}
                  for hour in range(HOURS_PER_DAY)],
        "weekdays": [{"dow": dow, "seconds": weekdays.get(dow, (0, 0))[0],
                      "sessions": weekdays.get(dow, (0, 0))[1]}
                     for dow in range(1, DAYS_PER_WEEK + 1)],
    }


# --------------------------------------------------------------------------- leaderboard

#: The start count behind a ``sorties`` figure, one row per pilot: every takeoff, and every birth
#: with no airbase behind it (DCS reports a pilot who spawned in the air without a place, so that
#: birth IS the start — the same pair ``plugins.missionstats.aar.reconstruct_sorties`` reads). It is
#: joined only when the ``missionstats`` plugin's table is there; every caller then raises its
#: takeoff sum to it. The aggregate is per pilot, so the ranking path may sort on it as it stands.
_AIR_START_CTE = f"""
starts AS MATERIALIZED (
    SELECT mst.init_id AS ucid, COUNT(*)::bigint AS air_starts
      FROM missionstats mst
      JOIN missions msm ON msm.id = mst.mission_id
     WHERE msm.{SERVER_FILTER}
       AND {{start_predicate}}
       {{start_period}}
     GROUP BY 1
),"""


def _starts_cte(period: str) -> str:
    """The ``starts`` CTE for the board in hand, its period clause resolved for that period.

    An ``all`` board compares no timestamp at all, so the clause is left out rather than pasted as
    ``1 = 1``: the aggregate is the expensive half of the statement, and a predicate it can drop is
    a scan it may prune.
    """
    clause = "" if period == "all" else f"AND {_start_period_clause(period)}"
    return _AIR_START_CTE.format(start_predicate=_start_predicate("mst."), start_period=clause)


def _starts_join(prefix: str) -> str:
    """The join that puts a pilot's start count in scope, *prefix* being the pilot column's own."""
    return f"LEFT JOIN starts st ON st.ucid = {prefix}player_ucid"


#: The same ``starts`` CTE over ``mv_site_air_starts``: the missionstats plugin's per-pilot, per-week
#: sum, collapsed to the pilot. Same alias, same column names, same MATERIALIZED shape, so the
#: expressions :func:`_metric` builds read it unchanged. It answers the ALL-TIME board only.
_AIR_START_VIEW_CTE = f"""
starts AS MATERIALIZED (
    SELECT player_ucid AS ucid, SUM(starts)::bigint AS air_starts
      FROM mv_site_air_starts
     WHERE {SERVER_FILTER}
     GROUP BY 1
),"""

#: The all-time page, in TWO PHASES. ``page`` ranks the pilots on the two aggregates the order
#: needs (the metric and the sort column) and materializes that page; ``detail`` then sums the wide
#: row over the page's pilots only — ~1.6 rows per pilot through the view's unique index, not the
#: whole view. The favourite airframe is a LATERAL over the same page, so no wide aggregate and no
#: per-row subquery sits on the ranking path.
_LEADERBOARD_VIEW_SQL = f"""
WITH {{starts}}page AS MATERIALIZED (
    SELECT ms.player_ucid AS player_ucid,
           COALESCE(p.name, 'Unknown') AS name,
           {{value}} AS value,
           {{sort_expr}} AS sort_value
      FROM mv_site_pilot_totals ms
      JOIN players p ON p.ucid = ms.player_ucid
      {{starts_join}}
     WHERE ms.{SERVER_FILTER}
     GROUP BY ms.player_ucid, p.name
    HAVING {{value}} > 0
     ORDER BY sort_value {{direction}} NULLS LAST, ms.player_ucid
     LIMIT %(limit)s OFFSET %(offset)s
), detail AS (
    SELECT page.player_ucid AS player_ucid,
           page.name AS name,
           page.value AS value,
           page.sort_value AS sort_value,
           {{detail_aggregates}}
      FROM page
      JOIN mv_site_pilot_totals ms
        ON ms.player_ucid = page.player_ucid
       AND ms.{SERVER_FILTER}
      {{starts_join}}
     GROUP BY page.player_ucid, page.name, page.value, page.sort_value
)
SELECT detail.player_ucid AS ucid,
       detail.name AS name,
       detail.value AS value,
       {{detail_list}},
       air.slot AS aircraft
  FROM detail
  LEFT JOIN LATERAL (
      SELECT a.slot
        FROM mv_site_pilot_aircraft a
       WHERE a.player_ucid = detail.player_ucid
         AND a.{SERVER_FILTER}
       ORDER BY a.playtime DESC, a.slot
       LIMIT 1) air ON TRUE
 ORDER BY detail.sort_value {{direction}} NULLS LAST, detail.player_ucid
"""

#: The bounded period: no view carries a mission timestamp, so both the ranking and the wide row are
#: aggregated from ``statistics`` JOIN ``missions`` over the bot's own period clause, the wide one
#: again for the page's pilots only.
_LEADERBOARD_RAW_SQL = f"""
WITH {{starts}}page AS MATERIALIZED (
    SELECT s.player_ucid AS player_ucid,
           COALESCE(p.name, 'Unknown') AS name,
           {{value}} AS value,
           {{sort_expr}} AS sort_value
      FROM statistics s
      JOIN missions m ON m.id = s.mission_id
      JOIN players p ON p.ucid = s.player_ucid
      {{starts_join}}
     WHERE m.{SERVER_FILTER} AND {{period}}
     GROUP BY s.player_ucid, p.name
    HAVING {{value}} > 0
     ORDER BY sort_value {{direction}} NULLS LAST, s.player_ucid
     LIMIT %(limit)s OFFSET %(offset)s
), detail AS (
    SELECT page.player_ucid AS player_ucid,
           page.name AS name,
           page.value AS value,
           page.sort_value AS sort_value,
           {{detail_aggregates}}
      FROM page
      JOIN statistics s ON s.player_ucid = page.player_ucid
      JOIN missions m ON m.id = s.mission_id
      {{starts_join}}
     WHERE m.{SERVER_FILTER} AND {{period}}
     GROUP BY page.player_ucid, page.name, page.value, page.sort_value
)
SELECT detail.player_ucid AS ucid,
       detail.name AS name,
       detail.value AS value,
       {{detail_list}},
       air.slot AS aircraft
  FROM detail
  LEFT JOIN LATERAL (
      SELECT s.slot
        FROM statistics s
        JOIN missions m ON m.id = s.mission_id
       WHERE s.player_ucid = detail.player_ucid
         AND m.{SERVER_FILTER} AND {{period}}
       GROUP BY s.slot
       ORDER BY SUM({_RAW_PLAY}) DESC, s.slot
       LIMIT 1) air ON TRUE
 ORDER BY detail.sort_value {{direction}} NULLS LAST, detail.player_ucid
"""


def _sort_expression(key: str, branch: tuple[str, str], starts: bool = False) -> str:
    """The expression the page is ORDERED on: the pilot's name, or the column's own aggregate."""
    return "LOWER(p.name)" if key == "name" else _metric(key, branch, starts)


def _detail_list() -> str:
    """One ``detail.<key>`` per column a row prints, in :data:`LEADERBOARD_COLUMNS`' order."""
    return ",\n       ".join(f"detail.{key}" for key in LEADERBOARD_COLUMNS)


def _detail_aggregates(branch: tuple[str, str], starts: bool = False) -> str:
    """One ``expr AS key`` per column a row prints, over the page's pilots only."""
    return ",\n           ".join(f"{_metric(key, branch, starts)} AS {key}"
                                for key in LEADERBOARD_COLUMNS)


def _order(sort: Any, direction: Any, metric: str) -> tuple[str, str]:
    """The sort key and direction this request resolves to, both from a FIXED set.

    An unknown column sorts by the board's own metric (which always is a column); an unknown or
    missing direction takes the column's default (:data:`DEFAULT_SORT_DIRECTION`).
    """
    wanted = str(sort or "").strip().lower()
    key = wanted if wanted in SORT_KEYS else metric
    fallback = DEFAULT_SORT_DIRECTION.get(key, "desc")
    chosen = str(direction or "").strip().lower()
    return key, (chosen if chosen in SORT_DIRECTIONS else fallback)


def _period_clause(period: Any) -> tuple[str, str]:
    """The bot's OWN period clause for *period*, and the name it resolved to.

    ``plugins.userstats.filter.PeriodFilter`` is the one definition of a period vocabulary, so the
    site does not grow a second one. Only the published period names are accepted (the ones
    ``/highscore`` offers); anything else is ``all``.
    """
    from plugins.userstats.filter import PeriodFilter

    known = PeriodFilter.list(None)
    wanted = str(period or "").strip().lower()
    if wanted not in known:
        wanted = "all"
    return PeriodFilter(wanted).filter(None), wanted


async def leaderboard(site: Any, pool: Any, metric: str = "playtime", period: str = "all",
                      offset: Any = 0, sort: Any = None, direction: Any = None,
                      air_starts: bool = True) -> dict:
    """One leaderboard page: the top pilots of *metric* over the site's servers, with every column.

    *metric* is one of :data:`LEADERBOARD_METRICS` (the ``/highscore`` set); an unknown name
    resolves to ``playtime`` and the answer states the metric it served. *period* is the bot's own
    period vocabulary, resolved by :func:`_period_clause`. *sort* and *direction* are the table's
    own: they resolve through :data:`SORT_KEYS` and :data:`SORT_DIRECTIONS` (a column or direction
    the page does not offer falls back to the metric and the column's default) and cannot reach the
    statement unvetted. Every row carries :data:`LEADERBOARD_COLUMNS` plus its favourite airframe;
    ``value`` is the ruled-on metric's figure for the row.

    SORTIES IS A FLIGHT COUNT, not a session count and not a bare takeoff sum: it is the recorded
    takeoffs raised to the event stream's own start count (:func:`_start_predicate`) when the
    ``missionstats`` plugin is loaded, so a pilot who spawned in the air is counted. Without that
    plugin the column is the takeoff sum, and the page no longer prints ``Takeoffs`` beside it —
    the same number twice.

    WHICH RELATION ANSWERS THE START COUNT. The all-time board reads ``mv_site_air_starts``, the
    missionstats plugin's hourly per-pilot, per-week aggregate; the CTE keeps its alias and column
    names, so :func:`_metric` reads it as it stands. A BOUNDED period keeps the raw aggregate over
    ``missionstats`` (:func:`_starts_cte`), because a week-grain view cannot answer a period that
    starts mid-week: its rows would silently widen the window by up to seven days and the sorties
    column would drift from the period the row states.

    ``mv_site_pilot_totals`` answers the all-time read: it holds one row per (server, pilot) with the
    metric list's sums, the session count and the takeoff/landing/ejection sums. The aggregate has
    no mission timestamp, so a bounded period still reads ``statistics`` JOIN ``missions`` — the
    column expressions are the same (:data:`COLUMN_SQL`), only the table differs.
    ``mv_site_pilot_aircraft`` answers the favourite airframe of the all-time page, joined LATERAL
    over the page's pilots only; the bounded period derives the same slot from the raw join, again
    over the page's pilots.

    ``air_starts`` states whether this statement needs the per-pilot start count. ``True`` — the
    default — joins it, so ``sorties`` is a flight count as described above. ``False`` builds no
    ``starts`` CTE at all: no ``LEFT JOIN starts``, no read of ``missionstats`` or
    ``mv_site_air_starts`` and no existence probe for either (a probe is a round trip too), and the
    row's ``sorties`` column answers the recorded takeoff sum. A caller that does not print the
    sortie column must pass ``air_starts=False``, so the page does not aggregate what it discards.

    The answer is capped at :data:`LEADERBOARD_PAGE_SIZE` rows and takes an ``offset``; there is no
    caller-supplied size. Both branches break a tie on ``player_ucid``, so paging is stable under
    every sort.

    THE ANSWER IS CACHED for :data:`OVERVIEW_TTLS`' window of this read, per (database, site, server
    set) and every argument that selects a different page — the metric, the period, the offset, the
    sort, the direction and ``air_starts``. A read that RAISES is not cached.
    """
    return await _overview_answer(
        "leaderboard", site, pool,
        lambda: _read_leaderboard(site, pool, metric, period, offset, sort, direction, air_starts),
        extra=(str(metric or "").strip().lower(), str(period or "").strip().lower(),
               _offset(offset), str(sort or ""), str(direction or ""), bool(air_starts)))


async def _read_leaderboard(site: Any, pool: Any, metric: str = "playtime", period: str = "all",
                            offset: Any = 0, sort: Any = None, direction: Any = None,
                            air_starts: bool = True) -> dict:
    """The leaderboard read itself: one page of the ranked rows with every printed column."""
    wanted = str(metric or "").strip().lower()
    if wanted not in METRIC_LABELS:
        wanted = "playtime"
    order_key, order_dir = _order(sort, direction, wanted)
    clause, resolved_period = _period_clause(period)
    branch = _METRIC_VIEW if resolved_period == "all" else _METRIC_RAW
    params = _params(site, limit=LEADERBOARD_PAGE_SIZE, offset=_offset(offset))
    async with pool.connection() as conn:
        if not air_starts:
            starts = False
            starts_cte = ""
        else:
            starts = await _table_exists(conn, "missionstats")
            if not starts:
                starts_cte = ""
            elif (resolved_period == "all"
                  and await _table_exists(conn, "mv_site_air_starts")):
                # the ALL-TIME board is the one read the view answers: the plugin's own per-pilot
                # aggregate, not a GROUP BY over the whole event stream on every request. A bounded
                # period keeps the raw stream, because the view's grain is the WEEK and a window
                # that starts mid-week would silently widen by up to seven days.
                starts_cte = _AIR_START_VIEW_CTE
            else:
                starts_cte = _starts_cte(resolved_period)
        fields = {"value": _metric(wanted, branch, starts),
                  "sort_expr": _sort_expression(order_key, branch, starts),
                  "detail_aggregates": _detail_aggregates(branch, starts),
                  "detail_list": _detail_list(),
                  "starts": starts_cte,
                  "starts_join": _starts_join(branch[0]) if starts else "",
                  "direction": SORT_DIRECTIONS[order_dir]}
        if resolved_period == "all":
            statement = _LEADERBOARD_VIEW_SQL.format(**fields)
        else:
            statement = _LEADERBOARD_RAW_SQL.format(period=clause, **fields)
        rows = await _fetch_all(conn, statement, params)
    return {
        "metric": wanted,
        "label": METRIC_LABELS[wanted],
        "period": resolved_period,
        "sort": order_key,
        "direction": order_dir,
        "columns": LEADERBOARD_COLUMNS,
        "offset": params["offset"],
        "limit": LEADERBOARD_PAGE_SIZE,
        "rows": [{"ucid": row.get("ucid"), "name": row.get("name"),
                  # the ranked figure is the statement's own `value` alias: a metric that is not
                  # one of the printed columns (ships, air targets, a ratio) has no column of its
                  # own to read, and looking it up by name silently answered 0 for every row.
                  "value": _number(row.get("value")),
                  "aircraft": row.get("aircraft") or "",
                  **{key: _number(row.get(key)) for key in LEADERBOARD_COLUMNS}}
                 for row in rows],
    }


# --------------------------------------------------------------------------- standing

#: The flights a pilot needs in the period before entering the standing's cohort. Without a floor
#: three lucky sorties top a K/D board, and every regular reads worse than they are.
STANDING_FLOOR: int = 10

#: The bands a standing card may name, in the order the card climbs them: ``(key, share, smallest
#: cohort that can have it)``. ``top10`` is an ABSOLUTE place, so a twelve-pilot site has no top 10
#: to reach and the card never names one — a target a pilot cannot reach is worse than no target.
STANDING_BANDS: tuple[tuple[str, float | None, int], ...] = (
    ("half", 0.50, 4),
    ("quarter", 0.25, 8),
    ("top10", None, 30),
)

#: The standing's cohort: every pilot of the site with at least ``%(floor)s`` flights in the period,
#: ranked on K/D (the leaderboard's own definition, so the two pages cannot disagree). ``ranked``
#: numbers the cohort once and ``size`` counts it; the cuts are the VALUE at the place each band
#: ends, so the card can state a distance in the metric's own units. ``ROW_NUMBER`` rather than
#: ``RANK``: a tie must not make two pilots share a place the card then reports as their own.
_STANDING_SQL = """
WITH {starts}cohort AS (
    SELECT {prefix}player_ucid AS ucid,
           {kd} AS value,
           {sorties} AS sorties
      FROM {relation}
      {joins}
     WHERE {where}
     GROUP BY 1
    HAVING {sorties} >= %(floor)s AND {kd} > 0
), ranked AS (
    SELECT ucid, value,
           ROW_NUMBER() OVER (ORDER BY value DESC, ucid) AS place,
           COUNT(*) OVER () AS size
      FROM cohort
)
SELECT (SELECT size FROM ranked LIMIT 1) AS size,
       (SELECT place FROM ranked WHERE ucid = %(ucid)s) AS place,
       (SELECT value FROM ranked WHERE ucid = %(ucid)s) AS value,
       (SELECT sorties FROM cohort WHERE ucid = %(ucid)s) AS sorties,
       (SELECT value FROM ranked
         WHERE place = LEAST(10, (SELECT size FROM ranked LIMIT 1))) AS top10_cut,
       (SELECT value FROM ranked
         WHERE place = CEIL((SELECT size FROM ranked LIMIT 1) * 0.25)) AS quarter_cut,
       (SELECT value FROM ranked
         WHERE place = CEIL((SELECT size FROM ranked LIMIT 1) * 0.50)) AS half_cut
"""


#: How long one pilot's standing answer stands, in seconds. The place is a LIVE figure — the
#: leaderboard states the same one — so the window is short: a flight recorded now reaches the card
#: within a minute. That minute is what a page view of one pilot costs the whole-cohort ranking.
STANDING_CACHE_TTL = 60.0

#: The most standing answers kept at once. One key is one pilot on one period of one site, so an
#: unbounded cache would grow with the roster; it is capped like :data:`PROGRESS_CACHE_SIZE`.
STANDING_CACHE_SIZE = 256

#: one cached standing answer per key: ``(monotonic stamp of the read's START, the pool the answer
#: came from, payload)``. The entry holds its pool, so the pool's ``id`` in the key cannot be handed
#: to another pool while the entry stands. The payload carries the "no ``missionstats`` table" state
#: too (``air_starts`` False), which is an answer, not a failure: the probe is cached with it.
_standing_cache: dict[tuple[Any, ...], tuple[float, Any, dict]] = {}
#: the build in flight per key, so views arriving together share one read instead of one each.
_standing_building: dict[tuple[Any, ...], Any] = {}


def _standing_key(site: Any, pool: Any, ucid: str, period: str,
                  floor: int) -> tuple[Any, ...]:
    """The cache key of one standing answer: the database, site, pilot, period and floor.

    Everything the answer depends on is in it. The DATABASE is in it because the cohort is a
    database's own: two sites that share a name on two databases are two different cohorts and must
    never share an entry. It is the pool's ``id`` rather than the pool itself, because a pool need
    not be hashable; the entry keeps the pool alive, so that id cannot be reused while it stands.
    The site's server set is in it because the statement binds those names; the period and the
    floor each select the cohort, not just the reader.
    """
    return (str(getattr(site, "key", "") or getattr(site, "name", "") or ""),
            tuple(_server_list(site)), ucid, period, floor, id(pool))


def _remember_standing(key: tuple[Any, ...], started: float, pool: Any, payload: dict) -> None:
    """File *payload* as *key*'s answer, dropping the oldest entry once over the cap."""
    _standing_cache[key] = (started, pool, payload)
    while len(_standing_cache) > STANDING_CACHE_SIZE:
        oldest = min(_standing_cache, key=lambda entry: _standing_cache[entry][0])
        _standing_cache.pop(oldest, None)


async def _build_standing(site: Any, pool: Any, ucid: str, period: str, floor: int,
                          key: tuple[Any, ...]) -> dict:
    """Run one standing read for *key* and cache what it answered.

    The stamp is taken when the read STARTS, so a slow cohort scan keeps its whole window after it
    lands instead of answering stale the moment it does. A read that raises caches nothing and
    leaves the key empty, so the next view retries it.
    """
    started = time.monotonic()
    try:
        answer = await _read_standing(site, pool, ucid, period, floor)
    finally:
        _standing_building.pop(key, None)
    _remember_standing(key, started, pool, answer)
    return answer


def forget_standing_reads() -> None:
    """Empty the standing cache (the suite's own entry point; a live process never needs it)."""
    _standing_cache.clear()
    _standing_building.clear()


async def pilot_standing(site: Any, pool: Any, ucid: Any, period: Any = "quarter",
                         floor: int = STANDING_FLOOR) -> dict:
    """One pilot's place in the site's K/D cohort for *period*, with the band cuts around them.

    The cohort is every pilot of the site's servers with at least *floor* flights in the period
    (:data:`STANDING_FLOOR`), ranked on the leaderboard's own K/D — kills over deaths by enemy
    action — so the card and the leaderboard cannot state two different K/Ds for one pilot. The
    flights are counted the way the rest of the site counts them (:func:`_metric`'s ``sorties``),
    so a pilot who only ever started in the air is not dropped from the cohort for it.

    The answer carries the numbers only, never a sentence: ``size`` (the cohort), ``place`` and
    ``value`` (the pilot's own, both ``None`` when they are not ranked), ``sorties`` (their flights
    in the period), and ``cuts`` — the metric's value at the last place of each band
    (:data:`STANDING_BANDS`). A band whose cohort is too small to have it answers ``None``, which is
    what lets the card name only a target that exists. ``period`` is the bot's own vocabulary and
    the answer states the one it served; a site with no session in the period answers ``size`` 0.

    THE ANSWER IS CACHED for :data:`STANDING_CACHE_TTL` seconds per (database, site, pilot, period,
    floor): the statement ranks the site's whole K/D cohort, so a page view pays for it at most once
    per window. Views arriving together share the build already in flight rather than each running
    the statement, and every caller receives its own copy. An install without the ``missionstats``
    table is an answer like any other and is cached with it; a read that RAISES is not cached, so
    the next view retries it.
    """
    wanted = str(ucid or "").strip()
    wanted_floor = max(int(floor), 1)
    _, resolved = _period_clause(period)
    key = _standing_key(site, pool, wanted, resolved, wanted_floor)
    entry = _standing_cache.get(key)
    if entry is not None and time.monotonic() - entry[0] < STANDING_CACHE_TTL:
        return copy.deepcopy(entry[2])
    build = _standing_building.get(key)
    if build is None or build.done():
        build = asyncio.ensure_future(
            _build_standing(site, pool, wanted, resolved, wanted_floor, key))
        _standing_building[key] = build
    # shielded: a view that goes away does not cancel the build the others are waiting on
    return copy.deepcopy(await asyncio.shield(build))


async def _read_standing(site: Any, pool: Any, ucid: str, period: str, floor: int) -> dict:
    """The standing read itself: one statement over the site's cohort for the period.

    *period* arrives resolved and *floor* coerced; resolving the period again answers the same pair.
    """
    clause, resolved = _period_clause(period)
    branch = _METRIC_VIEW if resolved == "all" else _METRIC_RAW
    params = _params(site, floor=floor, ucid=ucid)
    async with pool.connection() as conn:
        starts = await _table_exists(conn, "missionstats")
        if not starts:
            starts_cte = ""
        elif (resolved == "all"
              and await _table_exists(conn, "mv_site_air_starts")):
            starts_cte = _AIR_START_VIEW_CTE
        else:
            starts_cte = _starts_cte(resolved)
        if resolved == "all":
            # the sorties metric reads st.air_starts, so the join belongs here too
            relation, joins = "mv_site_pilot_totals ms", _starts_join("ms.") if starts else ""
            where = f"ms.{SERVER_FILTER}"
        else:
            relation = "statistics s JOIN missions m ON m.id = s.mission_id"
            joins = _starts_join(branch[0]) if starts else ""
            where = f"m.{SERVER_FILTER} AND {clause}"
        statement = _STANDING_SQL.format(
            starts=starts_cte, prefix=branch[0], kd=_metric("kd_ratio", branch, starts),
            sorties=_metric("sorties", branch, starts), relation=relation, joins=joins,
            where=where)
        row = await _fetch_one(conn, statement, params)
    size = _number(row.get("size"))
    place = _number(row.get("place"))
    cuts = {"top10": row.get("top10_cut"), "quarter": row.get("quarter_cut"),
            "half": row.get("half_cut")}
    return {
        "period": resolved,
        "floor": params["floor"],
        "size": size,
        "place": place or None,
        "value": (None if row.get("value") is None else float(row.get("value"))),
        "sorties": _number(row.get("sorties")),
        "cuts": {key: (None if value is None else float(value)) for key, value in cuts.items()},
        "air_starts": starts,
    }


# --------------------------------------------------------------------------- one pilot

_IDENTITY_SQL = f"""
SELECT p.ucid, p.name, p.discord_id
  FROM players p
 WHERE p.ucid = %(ucid)s
   AND EXISTS (SELECT 1
                 FROM statistics s
                 JOIN missions m ON m.id = s.mission_id
                WHERE s.player_ucid = p.ucid
                  AND m.{SERVER_FILTER})
"""

_LINKED_BY_UCID_SQL = f"""
SELECT p.ucid, p.name
  FROM players p
 WHERE p.discord_id = %(discord_id)s
   AND EXISTS (SELECT 1
                 FROM statistics s
                 JOIN missions m ON m.id = s.mission_id
                WHERE s.player_ucid = p.ucid
                  AND m.{SERVER_FILTER})
 ORDER BY p.last_seen DESC NULLS LAST, p.ucid
"""

_LINKED_BY_DISCORD_SQL = f"""
SELECT p.ucid, p.name
  FROM players p
 WHERE p.discord_id = %(discord_id)s
   AND EXISTS (SELECT 1
                 FROM statistics s
                 JOIN missions m ON m.id = s.mission_id
                WHERE s.player_ucid = p.ucid
                  AND m.{SERVER_FILTER})
 ORDER BY LOWER(COALESCE(p.name, '')), p.ucid
"""

async def my_ucids(site: Any, pool: Any, discord_id: Any) -> list[str]:
    """The UCIDs a Discord id owns on the site's servers, in the profile's own order.

    One read for the callers that need the identity and nothing else — the AAR download names the
    pilot's UCID and never renders a figure, so it must not pay for the whole profile.
    """
    try:
        wanted = int(discord_id)
    except (TypeError, ValueError):
        return []
    if wanted <= 0:
        return []
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _LINKED_BY_DISCORD_SQL, _params(site, discord_id=wanted))
    return [str(row.get("ucid")) for row in rows if row.get("ucid")]


_PILOT_TOTALS_SQL = f"""
SELECT COALESCE(SUM(EXTRACT(EPOCH FROM (COALESCE(s.hop_off, (NOW() AT TIME ZONE 'utc'))
                                       - s.hop_on))), 0)::bigint AS playtime,
       COUNT(*) AS sessions,
       COALESCE(SUM(s.kills), 0) AS kills,
       COALESCE(SUM(s.pvp), 0) AS pvp,
       COALESCE(SUM(s.deaths), 0) AS deaths,
       COALESCE(SUM(s.teamkills), 0) AS teamkills,
       COALESCE(SUM(s.takeoffs), 0) AS takeoffs,
       COALESCE(SUM(s.landings), 0) AS landings,
       COALESCE(SUM(s.crashes), 0) AS crashes,
       COALESCE(SUM(s.ejections), 0) AS ejections,
       COALESCE(SUM(s.kills_planes), 0) AS kills_planes,
       COALESCE(SUM(s.kills_helicopters), 0) AS kills_helicopters,
       COALESCE(SUM(s.kills_ground), 0) AS kills_ground,
       COALESCE(SUM(s.kills_sams), 0) AS kills_sams,
       COALESCE(SUM(s.deaths_pvp), 0) AS deaths_pvp
  FROM statistics s
  JOIN missions m ON m.id = s.mission_id
 WHERE s.player_ucid = ANY(%(ucids)s::text[])
   AND m.{SERVER_FILTER}
"""

_PILOT_BY_AIRCRAFT_SQL = f"""
SELECT s.slot AS aircraft,
       COALESCE(SUM(EXTRACT(EPOCH FROM (COALESCE(s.hop_off, (NOW() AT TIME ZONE 'utc'))
                                       - s.hop_on))), 0)::bigint AS playtime,
       COUNT(*) AS sessions
  FROM statistics s
  JOIN missions m ON m.id = s.mission_id
 WHERE s.player_ucid = ANY(%(ucids)s::text[])
   AND m.{SERVER_FILTER}
 GROUP BY 1
 ORDER BY 2 DESC NULLS LAST, 1
"""

_PILOT_BY_SERVER_SQL = f"""
SELECT m.server_name AS server_name,
       COALESCE(SUM(EXTRACT(EPOCH FROM (COALESCE(s.hop_off, (NOW() AT TIME ZONE 'utc'))
                                       - s.hop_on))), 0)::bigint AS playtime,
       COUNT(*) AS sessions
  FROM statistics s
  JOIN missions m ON m.id = s.mission_id
 WHERE s.player_ucid = ANY(%(ucids)s::text[])
   AND m.{SERVER_FILTER}
 GROUP BY 1
 ORDER BY 2 DESC NULLS LAST, 1
"""

_PILOT_RECENT_SQL = f"""
SELECT s.hop_on, s.hop_off, s.slot, m.server_name, m.mission_name,
       EXTRACT(EPOCH FROM (COALESCE(s.hop_off, (NOW() AT TIME ZONE 'utc')) - s.hop_on))::bigint
           AS playtime
  FROM statistics s
  JOIN missions m ON m.id = s.mission_id
 WHERE s.player_ucid = ANY(%(ucids)s::text[])
   AND m.{SERVER_FILTER}
 ORDER BY s.hop_on DESC
 LIMIT %(limit)s
"""

#: A pilot's sortie starts on the event stream — every takeoff and every birth with no airbase
#: behind it (:func:`_start_predicate`). One statement for every UCID the visitor's Discord account
#: owns, and only over the site's servers.
_AIR_START_SQL = f"""
SELECT mst.init_id AS ucid, COUNT(*)::bigint AS air_starts
  FROM missionstats mst
  JOIN missions msm ON msm.id = mst.mission_id
 WHERE msm.{SERVER_FILTER}
   AND mst.init_id = ANY(%(ucids)s::text[])
   AND {_start_predicate('mst.')}
 GROUP BY 1
"""


async def sortie_starts(conn: Any, site: Any, ucids: list[str]) -> dict[str, int] | None:
    """Sortie starts per UCID, or ``None`` when the ``missionstats`` plugin's table is absent.

    ``None`` and an empty dict mean different things and the pages read them that way: ``None`` is
    "this install has no event stream, so sorties can only be the takeoff count", while ``{}`` is
    "the stream is there and none of these pilots started a flight in the air".
    """
    if not await _table_exists(conn, "missionstats"):
        return None
    rows = await _fetch_all(conn, _AIR_START_SQL, _params(site, ucids=ucids))
    return {str(row.get("ucid")): int(_number(row.get("air_starts")))
            for row in rows if row.get("ucid")}


def _totals(row: dict) -> dict:
    """The pilot totals as JSON numbers."""
    return {key: _number(row.get(key)) for key in
            ("playtime", "sessions", "sorties", "kills", "pvp", "deaths", "teamkills",
             "takeoffs", "landings", "crashes", "ejections", "kills_planes",
             "kills_helicopters", "kills_ground", "kills_sams", "deaths_pvp")}


async def _pilot_detail(conn: Any, site: Any, ucids: list[str]) -> dict:
    """Every per-pilot figure over *ucids*, bound to the site's servers.

    ``sorties`` is the FLIGHT count: the takeoff sum, raised to the event stream's start count when
    the ``missionstats`` plugin is loaded (:func:`sortie_starts`), so a flight that began in the air
    is counted. ``air_starts`` states the corrections it carries — ``None`` when the install has no
    event stream, which is how the pages know the figure is a takeoff count alone.
    """
    params = _params(site, ucids=ucids)
    totals = await _fetch_one(conn, _PILOT_TOTALS_SQL, params)
    aircraft = await _fetch_all(conn, _PILOT_BY_AIRCRAFT_SQL, params)
    servers = await _fetch_all(conn, _PILOT_BY_SERVER_SQL, params)
    recent = await _fetch_all(conn, _PILOT_RECENT_SQL,
                              {**params, "limit": PILOT_RECENT_SESSIONS})
    starts = await sortie_starts(conn, site, ucids)
    answer = _totals(totals)
    answer["air_starts"] = None if starts is None else sum(starts.values())
    answer["sorties"] = max(answer["takeoffs"], answer["air_starts"] or 0)
    return {
        "totals": answer,
        "per_aircraft": [{"aircraft": row.get("aircraft"),
                          "playtime": _number(row.get("playtime")),
                          "sessions": _number(row.get("sessions"))} for row in aircraft],
        "per_server": [{"server_name": row.get("server_name"),
                        "playtime": _number(row.get("playtime")),
                        "sessions": _number(row.get("sessions"))} for row in servers],
        "recent": _plain(recent),
    }


def _empty_profile(ucid: str) -> dict:
    """The shape a profile answers with when the pilot has no session on the site."""
    totals = _totals({})
    totals["air_starts"] = None
    return {"ucid": ucid, "name": "", "found": False, "discord_id": -1, "ucids": [],
            "totals": totals, "per_aircraft": [], "per_server": [], "recent": [],
            "rating": None, "campaigns": []}


#: The competitive plugin's latest rating, one row per UCID. It carries no server column, so it is
#: read without the site filter and answers the same value on every site (see the module docstring).
_PILOT_RATING_SQL = """
SELECT skill_mu, skill_sigma, time
  FROM trueskill
 WHERE player_ucid = %(ucid)s
"""

#: The rating's recorded updates, one row per update, oldest first: the plugin's own union
#: (``plugins/competitive/reports.py``, class ``History``) — ``trueskill`` holds the current row and
#: ``trueskill_hist`` the superseded ones, so the two together are the series with no duplicate.
#: Unbounded on purpose: :func:`_downsample` bounds what the page DRAWS, and the row count is what
#: the panel's ``count`` reports.
_PILOT_RATING_SERIES_SQL = """
SELECT skill_mu, skill_sigma, time
  FROM (SELECT skill_mu, skill_sigma, time
          FROM trueskill
         WHERE player_ucid = %(ucid)s
         UNION
        SELECT skill_mu, skill_sigma, time
          FROM trueskill_hist
         WHERE player_ucid = %(ucid)s) recorded
 ORDER BY time ASC
"""


def _downsample(points: list[dict], limit: int = PILOT_RATING_POINTS) -> list[dict]:
    """*points* reduced to at most *limit* entries, the first and the last always kept.

    The kept indexes are evenly spaced over the whole series, so the drawn line is the recorded one
    at its own resolution rather than a stretch of the newest updates.
    """
    total = len(points)
    if total <= limit:
        return list(points)
    stride = (total - 1) / (limit - 1)
    return [points[index] for index in sorted({round(step * stride) for step in range(limit)})]


def _rating_points(rows: list[dict], limit: int = PILOT_RATING_POINTS) -> list[dict]:
    """Recorded updates as ``{"time", "mu", "sigma"}`` points, oldest first, downsampled.

    A row whose time or figures do not parse is not a point the page can place, so it is dropped
    from the series rather than drawn at an invented position.
    """
    points: list[dict] = []
    for row in rows or ():
        stamp = _stamp(row.get("time"))
        mu_value, sigma_value = row.get("skill_mu"), row.get("skill_sigma")
        if mu_value is None or sigma_value is None:
            continue
        try:
            mu, sigma = float(mu_value), float(sigma_value)
        except (TypeError, ValueError):
            continue
        if not isinstance(stamp, str) or not stamp:
            continue
        points.append({"time": stamp, "mu": mu, "sigma": sigma})
    return _downsample(points, limit)


def _conservative(row: dict) -> float | None:
    """The rating the competitive plugin DISPLAYS for *row*: ``μ − 3σ``, or ``None`` when unreadable.

    The same expression the plugin's own command uses (``plugins/competitive/commands.py``), so the
    page and the Discord reply cannot disagree about a pilot's rating.
    """
    try:
        return round(float(row.get("skill_mu")) - 3.0 * float(row.get("skill_sigma")), 2)
    except (TypeError, ValueError):
        return None


async def _pilot_rating(conn: Any, ucid: str) -> dict | None:
    """One pilot's competitive rating and its recorded updates, or ``None`` without the tables.

    ``trueskill`` is the PROBE and the gate: a site whose database has no such table renders no
    rating block at all, rather than an empty one. ``trueskill_hist`` is probed separately, because
    a plugin that predates it still answers the current rating and simply has no recorded earlier
    one — the panel's one-point state rather than an error.

    ``points`` is the plugin's own series, ``trueskill`` UNION ``trueskill_hist``, oldest first and
    downsampled to :data:`PILOT_RATING_POINTS`; ``count`` is how many points this answer carries.
    ``history`` is False when the series holds a single reading, which is what tells the page to
    draw no line at all instead of a flat one.
    """
    if not await _table_exists(conn, "trueskill"):
        return None
    current = await _fetch_one(conn, _PILOT_RATING_SQL, {"ucid": ucid})
    conservative = _conservative(current)
    if conservative is None:
        return None
    if await _table_exists(conn, "trueskill_hist"):
        rows = await _fetch_all(conn, _PILOT_RATING_SERIES_SQL, {"ucid": ucid})
    else:
        rows = [current]
    points = _rating_points(rows)
    return {
        "mu": _number(current.get("skill_mu")),
        "sigma": _number(current.get("skill_sigma")),
        "conservative": conservative,
        "points": points,
        "count": len(points),
        "history": len(points) > 1,
    }


#: The campaign tables the credits and badges panels read. All four must exist: a campaign list
#: with neither credits nor badges has nothing to show, so the panel is absent rather than empty.
_CAMPAIGN_TABLES = ("campaigns", "campaigns_servers", "credits", "players_badges")

#: The pilot's campaigns ON THIS SITE, newest first: the credits held in each and the badge earned.
#: A campaign belongs to servers, not to a site, so the site scope is the ``campaigns_servers``
#: join — the same membership rule every other figure on the page obeys.
_CAMPAIGNS_SQL = f"""
SELECT c.name, c.start, c.stop,
       cr.points,
       b.badge_name, b.badge_url
  FROM campaigns c
  LEFT JOIN (SELECT campaign_id, SUM(points) AS points
               FROM credits
              WHERE player_ucid = %(ucid)s
              GROUP BY campaign_id) cr ON cr.campaign_id = c.id
  LEFT JOIN players_badges b ON b.campaign_id = c.id AND b.player_ucid = %(ucid)s
 WHERE EXISTS (SELECT 1
                 FROM campaigns_servers cs
                WHERE cs.campaign_id = c.id
                  AND {SERVER_FILTER})
   AND (cr.points IS NOT NULL OR b.badge_name IS NOT NULL)
 ORDER BY c.start DESC
 LIMIT %(limit)s
"""


def _running(row: dict) -> bool:
    """Whether a campaign row is the one running now — ``stop`` may be NULL, meaning open-ended."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    start = row.get("start")
    stop = row.get("stop")
    if not isinstance(start, datetime) or start > now:
        return False
    return not isinstance(stop, datetime) or stop >= now


async def _campaigns(conn: Any, site: Any, ucid: str) -> list[dict]:
    """The credits and badges the pilot holds per campaign, or ``[]`` without the plugin's tables."""
    for table in _CAMPAIGN_TABLES:
        if not await _table_exists(conn, table):
            return []
    rows = await _fetch_all(conn, _CAMPAIGNS_SQL,
                            _params(site, ucid=ucid, limit=PILOT_CAMPAIGN_ROWS))
    return [{"name": row.get("name") or "",
             "points": _number(row.get("points")),
             "badge": row.get("badge_name") or "",
             "badge_url": row.get("badge_url") or "",
             "running": _running(row)} for row in rows]


async def pilot_profile(site: Any, pool: Any, ucid: str) -> dict:
    """ONE pilot by UCID: totals, per aircraft, per server, recent sessions, linked UCIDs, rating.

    The pilot is read ONLY if a session of theirs exists on one of the site's servers, and every
    figure is bound to those servers. The UCIDs of the same Discord link are listed when there are
    several, again only for UCIDs seen on the site — ``players`` itself carries no server column.
    A pilot with no session on the site answers ``found`` False with the same keys as a found one.

    The competitive rating is the ONE figure that is not site-scoped: ``trueskill`` has no server
    column, so it is one pilot's global rating. It is read for the REQUESTED UCID only (indexed
    single-UCID reads, a probe per table) — merging the linked UCIDs would invent a rating no match
    produced.
    """
    wanted = str(ucid or "").strip()
    if not wanted:
        return _empty_profile(wanted)
    async with pool.connection() as conn:
        row = await _fetch_one(conn, _IDENTITY_SQL, _params(site, ucid=wanted))
        if not row:
            return _empty_profile(wanted)
        try:
            discord_id = int(row.get("discord_id"))
        except (TypeError, ValueError):
            discord_id = -1
        identity = [{"ucid": wanted, "name": row.get("name") or ""}]
        linked: list[dict] = []
        if discord_id > 0:
            linked = await _fetch_all(conn, _LINKED_BY_UCID_SQL,
                                      _params(site, discord_id=discord_id))
        ucids = [wanted] + [str(item.get("ucid")) for item in linked
                            if item.get("ucid") and str(item.get("ucid")) != wanted]
        detail = await _pilot_detail(conn, site, ucids)
        rating = await _pilot_rating(conn, wanted)
    return {
        "ucid": wanted,
        "name": row.get("name") or "",
        "found": True,
        "discord_id": discord_id,
        "rating": rating,
        "ucids": [{"ucid": item.get("ucid"), "name": item.get("name") or ""} for item in identity]
                 + [{"ucid": item.get("ucid"), "name": item.get("name") or ""} for item in linked
                    if str(item.get("ucid")) != wanted],
        **detail,
    }


# --------------------------------------------------------------------------- one pilot, one period

#: The counters :func:`pilot_statistics` answers, in the order its statement selects them.
_PILOT_STAT_KEYS: tuple[str, ...] = (
    "playtime", "sessions", "missions",
    "kills", "kills_pvp", "kills_planes", "kills_helicopters", "kills_ships", "kills_sams",
    "kills_ground", "deaths", "deaths_pvp", "deaths_planes", "deaths_helicopters",
    "deaths_ships", "deaths_sams", "deaths_ground", "takeoffs", "landings", "ejections",
    "crashes", "teamkills",
)

#: ONE pilot's totals for ONE period: the legacy ``/stats`` reader's column set, expressed through
#: this module's own definitions — ``playtime`` is :data:`_RAW_PLAY` (a session still open counts up
#: to now) and ``sessions`` is one ``statistics`` row, the seat a pilot took. ``missions`` is the
#: distinct missions those sessions were flown in. The UCID is an equality term, so
#: ``idx_statistics_player_ucid`` answers the statement; the server list is the site's.
_PILOT_STAT_TOTALS_SQL = f"""
SELECT COALESCE(SUM({_RAW_PLAY}), 0)::bigint AS playtime,
       COUNT(*) AS sessions,
       COUNT(DISTINCT s.mission_id) AS missions,
       COALESCE(SUM(s.kills), 0) AS kills,
       COALESCE(SUM(s.pvp), 0) AS kills_pvp,
       COALESCE(SUM(s.kills_planes), 0) AS kills_planes,
       COALESCE(SUM(s.kills_helicopters), 0) AS kills_helicopters,
       COALESCE(SUM(s.kills_ships), 0) AS kills_ships,
       COALESCE(SUM(s.kills_sams), 0) AS kills_sams,
       COALESCE(SUM(s.kills_ground), 0) AS kills_ground,
       COALESCE(SUM(s.deaths), 0) AS deaths,
       COALESCE(SUM(s.deaths_pvp), 0) AS deaths_pvp,
       COALESCE(SUM(s.deaths_planes), 0) AS deaths_planes,
       COALESCE(SUM(s.deaths_helicopters), 0) AS deaths_helicopters,
       COALESCE(SUM(s.deaths_ships), 0) AS deaths_ships,
       COALESCE(SUM(s.deaths_sams), 0) AS deaths_sams,
       COALESCE(SUM(s.deaths_ground), 0) AS deaths_ground,
       COALESCE(SUM(s.takeoffs), 0) AS takeoffs,
       COALESCE(SUM(s.landings), 0) AS landings,
       COALESCE(SUM(s.ejections), 0) AS ejections,
       COALESCE(SUM(s.crashes), 0) AS crashes,
       COALESCE(SUM(s.teamkills), 0) AS teamkills
  FROM statistics s
  JOIN missions m ON m.id = s.mission_id
 WHERE s.player_ucid = %(ucid)s
   AND m.{SERVER_FILTER}
   AND {{period}}
"""

#: Whether the pilot has ANY session in the period on the site's servers — the flag that tells an
#: empty answer from a figure of zero.
_PILOT_STAT_PRESENT_SQL = f"""
SELECT EXISTS (
    SELECT 1
      FROM statistics s
      JOIN missions m ON m.id = s.mission_id
     WHERE s.player_ucid = %(ucid)s
       AND m.{SERVER_FILTER}
       AND {{period}}
) AS present
"""

#: The pilot's rows per AIRFRAME: playtime and session count as the profile page states them, plus
#: the kills and deaths the airframe was flown for. Ranked on playtime, ties broken by the slot.
_PILOT_STAT_AIRCRAFT_SQL = f"""
SELECT s.slot AS aircraft,
       COALESCE(SUM({_RAW_PLAY}), 0)::bigint AS playtime,
       COUNT(*) AS sessions,
       COALESCE(SUM(s.kills), 0) AS kills,
       COALESCE(SUM(s.deaths), 0) AS deaths
  FROM statistics s
  JOIN missions m ON m.id = s.mission_id
 WHERE s.player_ucid = %(ucid)s
   AND m.{SERVER_FILTER}
   AND {{period}}
 GROUP BY 1
 ORDER BY 2 DESC NULLS LAST, 1
"""

#: The pilot's rows per SERVER, same shape, ranked on playtime.
_PILOT_STAT_SERVER_SQL = f"""
SELECT m.server_name AS server_name,
       COALESCE(SUM({_RAW_PLAY}), 0)::bigint AS playtime,
       COUNT(*) AS sessions,
       COALESCE(SUM(s.kills), 0) AS kills,
       COALESCE(SUM(s.deaths), 0) AS deaths
  FROM statistics s
  JOIN missions m ON m.id = s.mission_id
 WHERE s.player_ucid = %(ucid)s
   AND m.{SERVER_FILTER}
   AND {{period}}
 GROUP BY 1
 ORDER BY 2 DESC NULLS LAST, 1
"""


async def pilot_statistics(site: Any, pool: Any, ucid: Any = "", period: Any = "all") -> dict:
    """ONE pilot's numbers for ONE period over the site's servers: totals, per airframe, per server.

    This is the LEGACY ``/stats`` reading, scoped and periodised the way the site's other reads are:
    one UCID (never the other UCIDs of the same Discord link — a link is a search key, not a
    quantity), the site's servers, and the bot's own period vocabulary
    (:func:`_period_clause`), so ``period`` means here what it means everywhere else. ``found`` is
    False when the pilot has no session in the period on the site's servers, and the totals are
    then zeros rather than absent keys.

    ``totals`` carries ``playtime`` (seconds), ``sessions`` (one ``statistics`` row each),
    ``missions`` (distinct missions flown), every kill counter of the legacy read with its
    ``kills_pvp`` figure and the ``kills_pve`` split derived from them, every death counter,
    ``takeoffs``, ``landings``, ``ejections``, ``crashes`` and ``teamkills``. ``kd_ratio`` and
    ``pvp_kd_ratio`` are :func:`_kd` — the site's one K/D rule, which answers ``None`` for a pilot
    with neither a kill nor a death rather than a zero nobody measured. ``per_aircraft`` and
    ``per_server`` carry playtime, sessions, kills and deaths, and their own K/D by the same rule.

    An EMPTY ``ucid`` answers the zeroed shape with ``found`` False and runs the statements anyway:
    the read has one code path, and a caller that names nobody is answered by it rather than by a
    branch beside it.
    """
    wanted = str(ucid or "").strip()
    clause, resolved = _period_clause(period)
    params = _params(site, ucid=wanted)
    async with pool.connection() as conn:
        present = await _fetch_one(conn, _PILOT_STAT_PRESENT_SQL.format(period=clause), params)
        totals = await _fetch_one(conn, _PILOT_STAT_TOTALS_SQL.format(period=clause), params)
        aircraft = await _fetch_all(conn, _PILOT_STAT_AIRCRAFT_SQL.format(period=clause), params)
        servers = await _fetch_all(conn, _PILOT_STAT_SERVER_SQL.format(period=clause), params)
    figures: dict[str, Any] = {key: _number(totals.get(key)) for key in _PILOT_STAT_KEYS}
    # the PvE split is the ONE figure the legacy reader states as a total only: its kills are
    # everything the pilot scored, its ``kills_pvp`` the player kills among them.
    figures["kills_pve"] = figures["kills"] - figures["kills_pvp"]
    figures["kd_ratio"] = _kd(figures["kills"], figures["deaths"])
    figures["pvp_kd_ratio"] = _kd(figures["kills_pvp"], figures["deaths_pvp"])
    return {
        "ucid": wanted,
        "period": resolved,
        "found": bool(present.get("present")),
        "totals": figures,
        "per_aircraft": [
            {"aircraft": row.get("aircraft") or "",
             "playtime": _number(row.get("playtime")),
             "sessions": _number(row.get("sessions")),
             "kills": _number(row.get("kills")),
             "deaths": _number(row.get("deaths")),
             "kd_ratio": _kd(row.get("kills"), row.get("deaths"))} for row in aircraft],
        "per_server": [
            {"server_name": row.get("server_name") or "",
             "playtime": _number(row.get("playtime")),
             "sessions": _number(row.get("sessions")),
             "kills": _number(row.get("kills")),
             "deaths": _number(row.get("deaths")),
             "kd_ratio": _kd(row.get("kills"), row.get("deaths"))} for row in servers],
    }


# --------------------------------------------------------------------------- pilot search

#: The match is on ``players``; the site scope is a probe of the per-pilot aggregate, whose unique
#: ``(server_name, player_ucid)`` index answers it — the raw statistics join is not read here.
_PILOT_SEARCH_SQL = f"""
SELECT p.ucid, p.name, p.last_seen
  FROM players p
 WHERE LOWER(p.name) LIKE %(pattern)s ESCAPE '\\'
   AND EXISTS (SELECT 1
                 FROM mv_site_pilot_totals ms
                WHERE ms.player_ucid = p.ucid
                  AND ms.{SERVER_FILTER})
 ORDER BY LOWER(p.name), p.ucid
 LIMIT %(limit)s OFFSET %(offset)s
"""


def _like_escape(value: str) -> str:
    """*value* with the LIKE metacharacters escaped, for a BOUND ``LIKE`` pattern."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def pilot_search(site: Any, pool: Any, query: str, offset: Any = 0) -> dict:
    """Pilots of the site whose NAME CONTAINS *query*, paged and ordered by name.

    The match is a contains term — ``LOWER(p.name) LIKE`` with a bound, lower-cased, ESCAPED pattern
    wrapped in ``%`` and joined by ``ESCAPE`` — the scope is the player's presence on the site's
    servers, the order is the lower-cased name, and the page is capped at
    :data:`SEARCH_PAGE_SIZE` rows. An empty query answers no rows and runs nothing.

    A leading wildcard keeps the planner off ``idx_players_name_lower``. That is deliberate: a
    search box that only finds the beginning of a name reads as a dead box, and ``players`` is small
    on every installation this serves. The index is NOT removed — the prefix form uses it, and a
    fast contains path belongs beside this function as its own change.
    """
    wanted = str(query or "").strip()
    page = {"query": wanted, "offset": _offset(offset), "limit": SEARCH_PAGE_SIZE, "rows": []}
    if not wanted:
        return page
    params = _params(site, pattern=f"%{_like_escape(wanted.lower())}%",
                     limit=SEARCH_PAGE_SIZE, offset=page["offset"])
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _PILOT_SEARCH_SQL, params)
    page["rows"] = [{"ucid": row.get("ucid"), "name": row.get("name"),
                     "last_seen": _stamp(row.get("last_seen"))} for row in rows]
    return page


# --------------------------------------------------------------------------- squadrons

#: The site's pilot set, read off the key view: ``mv_site_pilots`` holds one row per (server, pilot)
#: built from the same join, so the scoped DISTINCT over it is the identical set of pilots.
#: Both joins are LEFT so a squadron with no members, or whose members never flew here, is still a
#: row: ``members`` is the roster size and ``active_members`` the flown-here subset. A COUNT over a
#: NULL side is 0, which is the honest figure for each.
_SQUADRON_SQL = f"""
WITH site_players AS (
    SELECT DISTINCT player_ucid
      FROM mv_site_pilots
     WHERE {SERVER_FILTER}
)
SELECT sq.id, sq.name, sq.description, sq.image_url,
       COUNT(DISTINCT sm.player_ucid) AS members,
       COUNT(DISTINCT sp.player_ucid) AS active_members
  FROM squadrons sq
  LEFT JOIN squadron_members sm ON sm.squadron_id = sq.id
  LEFT JOIN site_players sp ON sp.player_ucid = sm.player_ucid
 GROUP BY sq.id, sq.name, sq.description, sq.image_url
 ORDER BY LOWER(sq.name), sq.id
"""

_SQUADRON_POINTS_SQL = f"""
SELECT sm.squadron_id AS squadron_id,
       COALESCE(SUM(cr.points), 0)::bigint AS campaign_points
  FROM squadron_members sm
  JOIN credits cr ON cr.player_ucid = sm.player_ucid
  JOIN campaigns_servers cs ON cs.campaign_id = cr.campaign_id
 WHERE cs.{SERVER_FILTER}
 GROUP BY 1
"""

_SQUADRON_RATING_SQL = f"""
SELECT sm.squadron_id AS squadron_id,
       COUNT(*) AS members,
       SUM(COALESCE(t.skill_mu, 25.0)) AS mu_total,
       SUM(POWER(COALESCE(t.skill_sigma, 25.0 / 3.0), 2)) AS sigma_sq_total
  FROM squadron_members sm
  LEFT JOIN trueskill t ON t.player_ucid = sm.player_ucid
 WHERE EXISTS (SELECT 1
                 FROM statistics s
                 JOIN missions m ON m.id = s.mission_id
                WHERE s.player_ucid = sm.player_ucid
                  AND m.{SERVER_FILTER})
 GROUP BY 1
"""

_TABLE_EXISTS_SQL = "SELECT to_regclass(%(name)s) IS NOT NULL AS present"


async def _table_exists(conn: Any, name: str) -> bool:
    """Whether a plugin's table exists in this database (its plugin may be unloaded)."""
    row = await _fetch_one(conn, _TABLE_EXISTS_SQL, {"name": name})
    return bool(row.get("present"))


def _combined_rating(row: dict, beta: float) -> float | None:
    """The squadron's combined TrueSkill rating, or ``None`` when it has no rated member.

    The formula is ``plugins.competitive.commands.Competitive.calculate_squadron_rating``: the
    mean ``mu`` and ``sqrt((sum(sigma^2) + n * BETA^2) / n)``, reported as ``mu - 3 * sigma``.
    """
    try:
        members = int(row.get("members") or 0)
    except (TypeError, ValueError):
        members = 0
    if members <= 0:
        return None
    mu = float(row.get("mu_total") or 0) / members
    variance = (float(row.get("sigma_sq_total") or 0) + members * beta * beta) / members
    return round(mu - 3.0 * math.sqrt(variance), 2)


async def squadrons(site: Any, pool: Any) -> list[dict]:
    """The site's squadrons: roster size, active member count, campaign points, and the rating.

    Every squadron in the database is listed, flown or not: a squadron with no members, or whose
    members have never flown on one of the site's servers, is still a row. ``members`` is the
    squadron's roster size (``COUNT(DISTINCT sm.player_ucid)``), while ``active_members`` counts
    only the members who have flown here. ``campaign_points`` sums the ``credits`` rows whose
    campaign is joined to the site through ``campaigns_servers``. The combined rating is read from
    ``trueskill`` only while ``plugins.competitive`` is loaded (its table exists) and is NOT
    site-scoped — TrueSkill holds one rating per pilot UCID and has no server column, so every site
    reports the same value for the same squadron. ``rating`` is ``None`` when competitive is not
    loaded or no member is rated, and ``rating_available`` states which of the two it is.

    ``[]`` — never an error — when this database has no ``squadrons`` table: the CreditSystem plugin
    is not loaded, so the vocabulary does not exist and no page can describe it. The existence probe
    runs on this function's OWN connection, so a caller pays one pool round trip for the answer
    including the probe.

    THE ANSWER IS CACHED for :data:`OVERVIEW_TTLS`' window of this read, per (database, site, server
    set): campaign points move at mission end and a roster moves when an operator edits it, so two
    minutes costs a visitor nothing. An install without the plugin's tables is an answer like any
    other and is cached with it; a read that RAISES is not cached.
    """
    return await _overview_answer("squadrons", site, pool,
                                  lambda: _read_squadrons(site, pool))


async def _read_squadrons(site: Any, pool: Any) -> list[dict]:
    """The squadron list read itself: the roster, the campaign points and the combined rating."""
    async with pool.connection() as conn:
        if not await _table_exists(conn, "squadrons"):
            return []
        rows = await _fetch_all(conn, _SQUADRON_SQL, _params(site))
        points = {int(row["squadron_id"]): _number(row.get("campaign_points"))
                  for row in await _fetch_all(conn, _SQUADRON_POINTS_SQL, _params(site))}
        competitive = await _table_exists(conn, "trueskill")
        ratings: dict[int, float] = {}
        if competitive:
            beta = 25.0 / 6.0
            try:
                from trueskill import BETA
                beta = float(BETA)
            except Exception:  # noqa: BLE001 - a rating is read only where its plugin is loaded
                pass
            for row in await _fetch_all(conn, _SQUADRON_RATING_SQL, _params(site)):
                rating = _combined_rating(row, beta)
                if rating is not None:
                    ratings[int(row["squadron_id"])] = rating
    return [{
        "id": row.get("id"),
        "name": row.get("name"),
        "description": row.get("description") or "",
        "image_url": row.get("image_url") or "",
        "members": _number(row.get("members")),
        "active_members": _number(row.get("active_members")),
        "campaign_points": points.get(int(row.get("id")), 0),
        "rating": ratings.get(int(row.get("id"))),
        "rating_available": competitive,
    } for row in rows]


#: One squadron's roster over the site's servers: the members that have a row on this site, each
#: with the figures the site's own views state. The site's pilot set comes from ``mv_site_pilots``
#: (the same join ``squadrons`` scopes on) and the per-pilot figures from ``mv_site_pilot_totals``,
#: so no statement here aggregates ``statistics`` or ``missionstats`` itself.
_SQUADRON_ROSTER_SQL = f"""
WITH site_players AS (
    SELECT DISTINCT player_ucid
      FROM mv_site_pilots
     WHERE {SERVER_FILTER}
), members AS (
    SELECT sm.player_ucid
      FROM squadron_members sm
      JOIN site_players sp ON sp.player_ucid = sm.player_ucid
     WHERE sm.squadron_id = %(squadron_id)s
), totals AS (
    SELECT ms.player_ucid,
           SUM(ms.playtime) AS playtime,
           SUM(ms.takeoffs) AS takeoffs,
           SUM(ms.kills) AS kills,
           SUM(ms.deaths_planes + ms.deaths_helicopters + ms.deaths_ships
               + ms.deaths_sams + ms.deaths_ground) AS deaths
      FROM mv_site_pilot_totals ms
     WHERE ms.{SERVER_FILTER}
     GROUP BY ms.player_ucid
)
SELECT p.ucid, p.name, p.last_seen,
       COALESCE(t.playtime, 0)::bigint AS playtime,
       COALESCE(t.takeoffs, 0)::bigint AS takeoffs,
       COALESCE(t.kills, 0)::bigint AS kills,
       COALESCE(t.deaths, 0)::bigint AS deaths
  FROM members mb
  JOIN players p ON p.ucid = mb.player_ucid
  LEFT JOIN totals t ON t.player_ucid = mb.player_ucid
 ORDER BY COALESCE(t.playtime, 0) DESC, LOWER(COALESCE(p.name, '')), p.ucid
"""

#: The credits one squadron's members hold, per member. The campaign join is
#: :data:`_SQUADRON_POINTS_SQL`'s own, so the split's total is the figure ``squadrons`` states.
_SQUADRON_CREDITS_SQL = f"""
SELECT cr.player_ucid AS ucid,
       COALESCE(SUM(cr.points), 0)::bigint AS points
  FROM credits cr
  JOIN campaigns_servers cs ON cs.campaign_id = cr.campaign_id
 WHERE cs.{SERVER_FILTER}
   AND cr.player_ucid = ANY(%(ucids)s::text[])
 GROUP BY 1
"""


def _kd(kills: Any, deaths: Any) -> float | None:
    """A pilot's K/D over the site: ``kills / deaths``, or the kills themselves when nothing died.

    The rule is :data:`METRIC_SQL`'s ``kd_ratio`` — one definition of the figure on this site — and
    a member with no recorded sortie at all answers ``None`` (the page prints its dash) rather than
    a zero that reads as a flown-but-unscored record.
    """
    scored = _number(kills)
    lost = _number(deaths)
    if not scored and not lost:
        return None
    return round(scored / lost, 2) if lost else round(float(scored), 2)


async def squadron_detail(site: Any, pool: Any, squadron_id: Any) -> dict | None:
    """One squadron of the site: its :func:`squadrons` row, its roster and its credit split.

    ``None`` — never an empty page — when the id is not a squadron :func:`squadrons` lists: the row
    is looked up in that answer, so a squadron with no members, or with no member who flew here, is
    still served (its roster is empty). ``None`` too when the database has no squadron tables (the
    CreditSystem plugin is not loaded): the vocabulary does not exist, so no page can describe it.

    ``rank`` and ``total`` are the list page's own order (campaign points, descending), read off the
    same answer rather than a second query — the masthead states "n of total" and the list states
    the same standing.

    The roster and the credits list only members with a row on this site's servers, and every
    figure is the site's own: playtime, takeoffs, kills and deaths come from
    ``mv_site_pilot_totals``, ``sorties`` is raised to the event stream's start count when the
    ``missionstats`` plugin is loaded (the site's own definition of a flight), and ``kd`` is
    :func:`_kd`. ``last_seen`` is the player record's own stamp.
    """
    try:
        wanted = int(squadron_id)
    except (TypeError, ValueError):
        return None
    async with pool.connection() as conn:
        if not await _table_exists(conn, "squadrons"):
            return None
    rows = await squadrons(site, pool)
    ordered = sorted(rows, key=lambda row: (-int(row.get("campaign_points") or 0),
                                            str(row.get("name") or "").lower()))
    found = next((entry for entry in ordered if int(entry.get("id") or 0) == wanted), None)
    if found is None:
        return None
    rank = ordered.index(found) + 1
    async with pool.connection() as conn:
        members = await _fetch_all(conn, _SQUADRON_ROSTER_SQL,
                                   _params(site, squadron_id=wanted))
        ucids = [str(member.get("ucid")) for member in members if member.get("ucid")]
        starts = await sortie_starts(conn, site, ucids) if ucids else None
        credits: dict[str, int] = {}
        if ucids and await _table_exists(conn, "credits"):
            for entry in await _fetch_all(conn, _SQUADRON_CREDITS_SQL,
                                          _params(site, ucids=ucids)):
                credits[str(entry.get("ucid"))] = int(_number(entry.get("points")))
    roster: list[dict] = []
    split: list[dict] = []
    for member in members:
        ucid = str(member.get("ucid") or "")
        takeoffs = _number(member.get("takeoffs"))
        roster.append({
            "ucid": ucid,
            "name": member.get("name") or "",
            "sorties": max(takeoffs, (starts or {}).get(ucid, 0)),
            "playtime": _number(member.get("playtime")),
            "kd": _kd(member.get("kills"), member.get("deaths")),
            "last_seen": _stamp(member.get("last_seen")),
        })
        if ucid in credits:
            split.append({"ucid": ucid, "name": member.get("name") or "",
                          "points": credits[ucid]})
    split.sort(key=lambda entry: (-entry["points"], str(entry["name"]).lower()))
    return {**found, "rank": rank, "total": len(ordered), "roster": roster, "credits": split}


# --------------------------------------------------------------------------- server board

#: ``mv_serverstats`` names its session count ``totalSorties`` (the userstats plugin's own word for
#: the ``statistics`` rows behind it). It is read here as ``sessions``: a session is a seat taken, not
#: a flight, and the page must not call it a sortie.
_BOARD_SQL = f"""
SELECT server_name,
       ("totalPlaytime"::bigint * 3600) AS playtime,
       "totalSorties" AS sessions
  FROM mv_serverstats
 WHERE {SERVER_FILTER}
"""


def _live_servers(live: Any) -> dict[str, Any]:
    """The live server objects keyed by name — ``ServiceBus.servers`` unless *live* is given."""
    if live is None:
        from .sites import live_servers as _registry
        live = _registry()
    items = getattr(live, "items", None)
    if callable(items):
        return {str(name): server for name, server in items()}
    return {str(getattr(server, "name", "")): server for server in (live or ())}


def _status_text(server: Any) -> str:
    """A server's status as its lower-cased name, or ``''`` when nothing readable carries one."""
    status = getattr(server, "status", None) if server is not None else None
    name = getattr(status, "name", status)
    return str(name or "").strip().lower()


def _active_players(server: Any) -> int:
    """How many players sit in a slot on *server*, read tolerantly from its in-memory roster."""
    players = getattr(server, "players", None) if server is not None else None
    if not players:
        return 0
    try:
        return sum(1 for player in players.values() if getattr(player, "active", False))
    except Exception:  # noqa: BLE001 - a half-read roster contributes nobody
        return 0


async def _board_figures(site: Any, pool: Any) -> dict[str, dict]:
    """The historical half of the fleet board, from the all-time aggregate, cached briefly.

    The aggregate is refreshed by the userstats plugin's hourly pass, so two views of the same
    minute cannot differ; the LIVE half of a board row (state, players in slots, mission, clocks)
    is read per call from the process registry and is never part of this answer, so
    ``servers_up``/``pilots_flying`` cannot lag. A read that RAISES is not cached.
    """
    return await _overview_answer("board_figures", site, pool,
                                  lambda: _read_board_figures(site, pool))


async def _read_board_figures(site: Any, pool: Any) -> dict[str, dict]:
    """One ``mv_serverstats`` statement, keyed by the server name its rows carry."""
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _BOARD_SQL, _params(site))
    return {str(row.get("server_name")): dict(row) for row in rows}


async def server_board(site: Any, pool: Any, live: Any = None) -> list[dict]:
    """One row per site server: up or not, pilots flying now, all-time playtime and sessions.

    The live half is read from the in-process roster (the same objects the dashboard reads), never
    queried: ``online`` is the process being up, ``players_online`` the players sitting in a slot.
    The database half is the all-time aggregate ``mv_serverstats`` (refreshed by the userstats
    plugin's hourly refresh), not the raw statistics join. A server with no recorded session is
    still a row, at zero, and every row carries :data:`BOARD_WINDOW_LABEL` as its window.

    THE DATABASE HALF IS CACHED for :data:`OVERVIEW_TTLS`' window of this read, per (database, site,
    server set); the live half is read on EVERY call, so a board row's live figures are as fresh as
    the roster itself.
    """
    servers = _server_list(site)
    figures = await _board_figures(site, pool)
    registry = _live_servers(live)
    board: list[dict] = []
    for name in servers:
        server = registry.get(name)
        status = _status_text(server)
        figures_row = figures.get(name, {})
        board.append({
            "server_name": name,
            "online": status in ONLINE_STATUSES,
            "status": status,
            "players_online": _active_players(server),
            "playtime": _number(figures_row.get("playtime")),
            "sessions": _number(figures_row.get("sessions")),
            "window": BOARD_WINDOW_LABEL,
        })
    return board


# --------------------------------------------------------------------------- the fleet

#: The live blocks' cache window, in seconds: the same 300 s the bot's own status embed caches its
#: ``getFog`` read for. Weather and extensions are RPCs to the server and the weekly schedule is the
#: scheduler plugin's own config, so one page view must not cost a round trip or a plugin call —
#: :func:`live_read` answers the cached snapshot and refreshes it off the render path.
LIVE_READ_TTL = 300

#: How long a live read that is NOT ready stands. ``down`` and ``failed`` describe a MOMENT: a server
#: starting, stopping or recovering flips them within seconds, and a 300 s window kept telling a
#: visitor a running server was off long after it had started.
LIVE_STALE_TTL = 20

#: How long the extensions RPC may take before this read answers without it. A page render must not
#: wait on a slow node for a decorative list.
EXTENSIONS_TIMEOUT = 5.0

#: The states ONE block of a live read can be in, beside the payload's own :data:`LIVE_READY` /
#: :data:`LIVE_DOWN` / :data:`LIVE_FAILED`: ``ready`` carries figures, ``failed`` is a block whose
#: read did not answer (the page says so in one sentence and draws nothing else of it), and
#: ``empty`` is a block the mission or the plugin simply states nothing for.
BLOCK_READY = "ready"
BLOCK_FAILED = "failed"
BLOCK_EMPTY = "empty"

#: The client-integrity switches, in the page's order, as ``(settings key, path, default, in force
#: when TRUE)``. ``path`` is where the value lives — ``settings`` itself or its ``advanced`` block.
#: The table itself lives in :mod:`.readmodels.servers` (imported above) so the one-server
#: ``/api/v1`` read reports the SAME switches from the same declaration.

#: the statuses a live read can be in besides ``ready``.
LIVE_PENDING = "pending"
LIVE_DOWN = "down"
LIVE_FAILED = "failed"
LIVE_READY = "ready"


def _text(value: Any) -> str:
    """*value* as a stripped string; anything unreadable is ``''``."""
    return str(value).strip() if value is not None and not isinstance(value, bool) else ""


def _float(value: Any) -> float | None:
    """*value* as a float, or ``None`` — a tolerant read of a DCS-reported number."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _settings(server: Any) -> dict:
    """A server's own settings block as a dict (``{}`` when it carries none)."""
    return _shared_settings(server)


def _advanced(server: Any) -> dict:
    """The ``advanced`` block of a server's settings as a dict (``{}`` when it carries none)."""
    return _shared_advanced(server)


def _mission_of(server: Any) -> Any:
    """The server's current mission object, or ``None``."""
    return getattr(server, "current_mission", None) if server is not None else None


def _side_counts(server: Any) -> dict[str, int]:
    """The players sitting in a slot per coalition, keyed ``blue``/``red``."""
    counts = {"blue": 0, "red": 0}
    players = getattr(server, "players", None) if server is not None else None
    if not players:
        return counts
    try:
        for player in players.values():
            if not getattr(player, "active", False):
                continue
            side = str(getattr(getattr(player, "side", None), "name", "") or "").strip().lower()
            if side in counts:
                counts[side] += 1
    except Exception:  # noqa: BLE001 - a half-read roster contributes nobody
        return {"blue": 0, "red": 0}
    return counts


def _capacity(reported: int, taken_by_other: int, seats: int | None) -> int:
    """The seats *reported* can still offer once the other coalition holds *taken_by_other*.

    Every player on one side is one fewer seat for the other, and no side can offer more than the
    server admits; a server that states no ``maxPlayers`` is left with the mission's own count.
    """
    if not seats:
        return reported
    return max(min(reported, int(seats) - taken_by_other), 0)


def _slots(server: Any) -> tuple[dict, dict]:
    """``(blue, red)`` as ``{"current", "total", "reported"}`` — the live count and the seats left.

    ``total`` is what the side can still fill: the mission's ``num_slots_blue`` / ``num_slots_red``,
    capped by the seats the server admits (``settings.maxPlayers`` less the bot's observer) MINUS
    the players the other side already holds. ``reported`` says whether the MISSION has seats on
    that side at all, so a side whose share the other has used up still prints its own ``0 / 0``
    instead of the no-slots sentence — that sentence is about the mission, not about occupancy.
    """
    mission = _mission_of(server)
    counts = _side_counts(server)
    seats = _max_players(server)

    def reported(key: str) -> int:
        return int(_number(getattr(mission, key, 0)) or 0) if mission is not None else 0

    blue_reported, red_reported = reported("num_slots_blue"), reported("num_slots_red")
    return ({"current": counts["blue"], "reported": bool(blue_reported),
             "total": _capacity(blue_reported, counts["red"], seats)},
            {"current": counts["red"], "reported": bool(red_reported),
             "total": _capacity(red_reported, counts["blue"], seats)})


def _max_players(server: Any) -> int | None:
    """The seats a real player can take (``settings.maxPlayers`` less the observer slot), or None."""
    return _shared_max_players(server)


def _restart_seconds(server: Any) -> int | None:
    """Seconds until the scheduled restart, or ``None`` — the embed's own rule.

    Only a server with a ``restart_time`` and NOT in maintenance reports a countdown; a restart in
    the past answers ``None`` rather than a negative figure.
    """
    return _shared_restart_seconds(server)


def _address(server: Any) -> str:
    """``public_ip:port`` for a server, or ``''`` when the node reports no address.

    The port is the DCS port players join on (``settings.port``, 10308 when unstated) — the value
    the Discord status embed prints. ``Server.port`` is NOT it: that field carries the server
    process's own bot port, the internal RPC port the bot talks to the process on.
    """
    return _shared_address(server)


def _mission_clock(mission: Any) -> dict[str, str]:
    """The in-mission date and time as ``{"date", "time"}``, or two empty strings.

    ``Mission.date`` is the mission's own calendar date and ``start_time`` the clock at its start;
    adding the elapsed ``mission_time`` gives the moment the mission has reached. ``date`` arrives
    as a ``datetime`` from one DCS build and as an ISO-ish string from another, so both shapes are
    rendered (a formatted date, or the raw value beside the elapsed clock).
    """
    if mission is None:
        return {"date": "", "time": ""}
    elapsed = int(_number(getattr(mission, "mission_time", 0)) or 0)
    start = int(_number(getattr(mission, "start_time", 0)) or 0)
    if start <= 0:
        # a mission the bot did not start itself can reach the page with its start time unset, and
        # a clock counting from midnight reads as "00:00:00" beside a server at 06:50
        from services.radar.bullseye import start_time_of

        start = start_time_of(getattr(mission, "filename", "") or "")
    date = getattr(mission, "date", None)
    if isinstance(date, datetime):
        moment = datetime.fromtimestamp(date.timestamp() + start + elapsed)
        return {"date": f"{moment:%d %b %Y}", "time": f"{moment:%H:%M:%S}"}
    if not _text(date):
        # no date to anchor it, but a start time is still a clock: a mission that begins at 06:50
        # reads 06:50, never midnight
        if start <= 0:
            return {"date": "", "time": ""}
        return {"date": "", "time": str(timedelta(seconds=max(start + elapsed, 0))).zfill(8)}
    return {"date": _text(date),
            "time": str(timedelta(seconds=max(start + elapsed, 0))).zfill(8)}


#: The public spelling of the in-mission clock: the radar page prints the same value the server page
#: does, so the two cannot disagree about what time it is in a running mission.
mission_clock = _mission_clock


def _limits(server: Any) -> list[dict]:
    """Every client-integrity switch with whether it is IN FORCE, in :data:`LIMIT_FLAGS`' order."""
    return _shared_limits(server)


def _bot_version(server: Any) -> str:
    """The bot's own version as the server's node reports it (``sub_version`` appended), or ``''``."""
    node = getattr(server, "node", None) if server is not None else None
    version = _text(getattr(node, "bot_version", None))
    sub = getattr(node, "sub_version", None)
    if version and isinstance(sub, str) and sub.strip() and sub.strip() != "0":
        return f"{version}.{sub.strip()}"
    return version


def _live_key(server: Any) -> str:
    """The name a live read is cached under (the server's own name)."""
    return _text(getattr(server, "name", None)) if server is not None else ""


def _plain_version(value: Any) -> str:
    """An extension's version, or ``''`` for the spellings that mean "there is no version"."""
    text = _text(value)
    return "" if text.lower() in ("n/a", "n.a.", "na", "-", "none") else text


def _extensions_payload(entries: Any) -> list[dict]:
    """The public extension render as plain dicts: name, version, value lines, withheld count."""
    rows: list[dict] = []
    for entry in entries or ():
        if not isinstance(entry, dict):
            continue
        name = _text(entry.get("name"))
        if not name:
            continue
        rows.append({"name": name, "version": _plain_version(entry.get("version")),
                     "value": _text(entry.get("value")),
                     "withheld": int(_number(entry.get("withheld")) or 0)})
    return rows


# --------------------------------------------------------------------------- the weekly schedule

#: The scheduler block's three states inside a live read. ``ready`` carries the week, ``absent`` is
#: the case no page may draw at all (no Scheduler plugin, no ``schedule``, or the trivial always-on
#: week), and ``failed`` is a config this read could not take apart — the page states that in one
#: sentence and still draws no grid.
SCHEDULE_READY = "ready"
SCHEDULE_ABSENT = "absent"
SCHEDULE_FAILED = "failed"

#: the one week that means "no schedule": a server that always runs.
SCHEDULE_TRIVIAL = {"00-24": "YYYYYYY"}

#: the letters a day cell may carry: ``Y`` runs, ``N`` off, ``P`` shuts down with no players.
SCHEDULE_LETTERS = "YNP"

#: the day count of one period's pattern.
SCHEDULE_DAYS = 7


def _scheduler(server: Any) -> Any:
    """The connected bot's ``Scheduler`` cog — the plugin's own per-server config — or ``None``.

    Read through the service registry (``BotService.bot.cogs['Scheduler']``), never from a second
    parse of ``scheduler.yaml``. A process with no bus, no bot or no plugin answers ``None``.
    """
    try:
        from core.services.registry import ServiceRegistry
        from services.bot.service import BotService

        bot = getattr(ServiceRegistry.get(BotService), "bot", None)
        cogs = getattr(bot, "cogs", None)
        return cogs.get("Scheduler") if cogs is not None else None
    except Exception:  # noqa: BLE001 - an absent bot or plugin is "no schedule", not an error
        return None


def _schedule_rows(schedule: dict) -> list[dict]:
    """Every readable period of a ``schedule`` map as ``{"period", "days"}``, in file order.

    A period is ``"HH-HH"`` and its value exactly seven letters of :data:`SCHEDULE_LETTERS`; the
    block's own ``timezone`` key is not a period and every entry this read cannot take apart is
    dropped rather than guessed into a state.
    """
    rows: list[dict] = []
    for period, pattern in schedule.items():
        name = _text(period)
        if not name or name == "timezone":
            continue
        days = _text(pattern).upper()
        if len(days) != SCHEDULE_DAYS or any(day not in SCHEDULE_LETTERS for day in days):
            continue
        rows.append({"period": name, "days": days})
    return rows


def _schedule_payload(server: Any) -> dict:
    """The server's weekly schedule as the live read carries it — ``state``, ``rows``, ``timezone``.

    The plugin is asked HERE, inside the cached read, so a page render never reaches it. The
    timezone is the config's own; the ``schedule`` block may state it instead, so that key is read
    as a fallback.
    """
    empty = {"state": SCHEDULE_ABSENT, "rows": [], "timezone": ""}
    scheduler = _scheduler(server)
    if scheduler is None:
        return empty
    try:
        config = scheduler.get_config(server)
    except Exception as ex:  # noqa: BLE001 - a plugin that will not answer is one sentence
        _warn(_live_key(server), "schedule", ex)
        return {**empty, "state": SCHEDULE_FAILED}
    if not isinstance(config, dict):
        return empty
    schedule = config.get("schedule")
    if not isinstance(schedule, dict) or not schedule or schedule == SCHEDULE_TRIVIAL:
        return empty
    rows = _schedule_rows(schedule)
    if not rows:
        return {**empty, "state": SCHEDULE_FAILED}
    timezone = _text(config.get("timezone")) or _text(schedule.get("timezone"))
    return {"state": SCHEDULE_READY, "rows": rows, "timezone": timezone}


#: one cached live reading per server name: ``(monotonic stamp, payload)``.
_live_cache: dict[str, tuple[float, dict]] = {}
#: the refresh in flight per server name, so a second page view joins it instead of firing another.
_live_refreshing: dict[str, Any] = {}


def _warn(name: str, block: str, ex: BaseException) -> None:
    """One warning line for a live block that did not answer: the server, the block, the failure type.

    Never the payload and never ``exc_info``: a DCS reply carries mission data this line must not
    copy into the log.
    """
    log.warning("%s: the %s read did not answer (%s)", name or "?", block, type(ex).__name__)


async def _bounded(call: Any, timeout: float, name: str, block: str) -> Any:
    """Await ``call()`` for at most *timeout* seconds; ``None`` when it hung or refused.

    A block's failure is one warning line and NOTHING else: the caller keeps whatever it already
    holds and states the block as failed, so a silent RPC never pins the rest of the payload.
    """
    try:
        return await asyncio.wait_for(call(), timeout)
    except Exception as ex:  # noqa: BLE001 - a hung or refusing RPC is one sentence, not an error
        _warn(name, block, ex)
        return None


def _payload(state: str, weather: Any = None, extensions: Any = None,
             schedule: Any = None, weather_state: str | None = None,
             extensions_state: str | None = None) -> dict:
    """A live read's answer: its state, the three blocks, and each block's own state.

    ``weather_state`` / ``extensions_state`` are :data:`BLOCK_READY`, :data:`BLOCK_FAILED` or
    :data:`BLOCK_EMPTY`, and default from what the block carries: a block with figures is ready, one
    without is empty.
    """
    entries = list(extensions or ())
    return {
        "state": state,
        "weather": weather,
        "weather_state": weather_state or (BLOCK_READY if weather is not None else BLOCK_EMPTY),
        "extensions": entries,
        "extensions_state": extensions_state or (BLOCK_READY if entries else BLOCK_EMPTY),
        "schedule": schedule or {"state": SCHEDULE_ABSENT, "rows": [], "timezone": ""},
    }


async def _read_live(server: Any) -> dict:
    """Read the server's weather, public extensions and weekly schedule — the ONE live read.

    The weather block starts from the mission object. While the server's status is ``loading`` no
    DCS weather RPC is sent: the block answers from the mission object (empty when it carries no
    weather) and the extensions render is still asked. A ``running`` or ``paused`` server asks
    ``getFog``; when the mission object carries weather that is the only weather RPC. When it
    carries none, ``getFog`` and ``getWeatherInfo`` are asked together in one gather, so both share
    one :data:`FOG_TIMEOUT` bound; ``getWeatherInfo`` answering nothing is :data:`BLOCK_FAILED`,
    its answer carrying neither ``weather`` nor ``clouds`` is :data:`BLOCK_EMPTY`, and a
    weather/clouds block in the answer is :data:`BLOCK_READY`. The extensions render is bounded by
    :data:`EXTENSIONS_TIMEOUT`. Every RPC that does not answer logs one :func:`_warn` line.
    """
    name = _live_key(server)
    # the schedule is the plugin's per-server config, in process: it is read whether the server is
    # up or not, so a stopped server still states the week it will run on
    schedule = _schedule_payload(server)
    status = _status_text(server)
    if status not in ONLINE_STATUSES:
        return _payload(LIVE_DOWN, schedule=schedule)
    try:
        weather = _weather_payload(server, None)
        weather_state = BLOCK_READY if weather is not None else BLOCK_EMPTY
    except Exception as ex:  # noqa: BLE001 - a half-read weather block states nothing
        _warn(name, "weather", ex)
        weather, weather_state = None, BLOCK_FAILED
    if status == "loading":
        entries = await _bounded(lambda: server.render_extensions(public=True),
                                 EXTENSIONS_TIMEOUT, name, "extensions")
    elif weather_state == BLOCK_READY:
        fog, entries = await asyncio.gather(
            _bounded(lambda: server.send_to_dcs_sync({"command": "getFog"}),
                     FOG_TIMEOUT, name, "weather"),
            _bounded(lambda: server.render_extensions(public=True),
                     EXTENSIONS_TIMEOUT, name, "extensions"))
        if isinstance(fog, dict):
            try:
                weather = _weather_payload(server, fog) or weather
            except Exception:  # noqa: BLE001 - the mission's own figures already answer the block
                pass
    else:
        fog, answer, entries = await asyncio.gather(
            _bounded(lambda: server.send_to_dcs_sync({"command": "getFog"}),
                     FOG_TIMEOUT, name, "weather"),
            _bounded(lambda: server.send_to_dcs_sync({"command": "getWeatherInfo"}),
                     FOG_TIMEOUT, name, "weather"),
            _bounded(lambda: server.render_extensions(public=True),
                     EXTENSIONS_TIMEOUT, name, "extensions"))
        if answer is None:
            weather_state = BLOCK_FAILED
        elif isinstance(answer, dict) and (answer.get("weather") or answer.get("clouds")):
            try:
                weather = _weather_payload(server, fog, answer=answer)
                weather_state = BLOCK_READY if weather is not None else BLOCK_EMPTY
            except Exception as ex:  # noqa: BLE001 - the fallback is one attempt, not a retry loop
                _warn(name, "weather", ex)
        else:
            weather_state = BLOCK_EMPTY
    if entries is None:
        extensions, extensions_state = [], BLOCK_FAILED
    else:
        extensions, extensions_state = _extensions_payload(entries), BLOCK_READY
    return _payload(LIVE_READY, weather, extensions, schedule,
                    weather_state=weather_state, extensions_state=extensions_state)


def _refresh_live(server: Any, name: str) -> None:
    """Schedule one background refresh of *server*'s live read; a running one is reused."""
    running = _live_refreshing.get(name)
    if running is not None and not running.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover - a page render always runs inside a loop
        return

    async def run() -> None:
        try:
            answer = await _read_live(server)
        except Exception as ex:  # noqa: BLE001 - a read that blew up is a cached failure, not a pin
            _warn(name, "live", ex)
            answer = _payload(LIVE_FAILED)
        finally:
            _live_refreshing.pop(name, None)
        _live_cache[name] = (time.monotonic(), answer)

    task = loop.create_task(run())
    _live_refreshing[name] = task


def live_read(server: Any) -> dict:
    """The cached live read for *server*, refreshing it in the background when it is stale.

    NEVER AWAITS: a page view answers the snapshot at hand and schedules the next one, so the two
    RPCs behind this block (``getFog`` and the public extensions render) never sit on the render
    path. EVERY outcome is cached — ready, down and failed — so ``pending`` is the state of the very
    first view of a server this process has not read yet, and never again after that: the page says
    so in one sentence instead of drawing empty instruments.

    A SNAPSHOT THAT CONTRADICTS THE ROSTER IS NOT SERVED. A read taken while the server was off says
    ``down``; once the roster says the server is up, that answer is stale the moment it is asked for,
    whatever its age. The read is refreshed at once and the caller is told the read is in flight —
    saying "the server is not running" about a running server is worse than one view without
    figures. A ready snapshot is dropped the same way when the server stops.
    """
    name = _live_key(server)
    if not name:
        return _payload(LIVE_PENDING)
    now = time.monotonic()
    entry = _live_cache.get(name)
    if entry is None:
        _refresh_live(server, name)
        return _payload(LIVE_PENDING)
    payload = dict(entry[1])
    online = _status_text(server) in ONLINE_STATUSES
    reads_online = payload.get("state") != LIVE_DOWN
    # THE MEMORY HALF IS RECOMPOSED ON EVERY CALL. The weather is the mission's own dict — no RPC,
    # no statement — so a snapshot cached while the mission was still loading (state ``ready`` with
    # an empty weather block) must not hide the weather for its whole window. Only an EMPTY block is
    # filled: a payload already carrying figures, live visibility included, is left alone.
    if payload.get("state") == LIVE_READY and not payload.get("weather"):
        try:
            fresh = _weather_payload(server, None)
        except Exception as ex:  # noqa: BLE001 - a half-read mission keeps the cached answer
            _warn(name, "weather", ex)
            fresh = None
        if fresh:
            payload["weather"] = fresh
            payload["weather_state"] = BLOCK_READY
    window = LIVE_READ_TTL if payload.get("state") == LIVE_READY else LIVE_STALE_TTL
    if not payload.get("weather"):
        # an empty weather block is re-read like a non-ready answer: the mission may simply not have
        # published its figures yet
        window = min(window, LIVE_STALE_TTL)
    if now - entry[0] >= window or online != reads_online:
        _refresh_live(server, name)
    if online != reads_online:
        # the schedule is the plugin's config and states itself whether the server runs, so it
        # survives the wait this answer imposes on the live blocks
        return _payload(LIVE_PENDING, schedule=payload.get("schedule"))
    return payload


def prefetch_live(servers: Any = None) -> int:
    """Schedule a live read for every ONLINE server whose cached answer is stale or absent.

    A page already does this for the one server it shows; a fleet view warms all of them, so the
    first visit to a server's page is not the one that pays the read. Never raises: a server that
    cannot be read caches that outcome like any other. Returns how many reads it scheduled.
    """
    registry = _live_servers(servers)
    scheduled = 0
    for server in list(registry.values()):
        name = _live_key(server)
        if not name or _status_text(server) not in ONLINE_STATUSES:
            continue
        entry = _live_cache.get(name)
        if entry is not None and time.monotonic() - entry[0] < LIVE_READ_TTL:
            continue
        try:
            live_read(server)
        except Exception as ex:  # noqa: BLE001 - a prefix is an optimisation, never a failure
            _warn(name, "live", ex)
            continue
        scheduled += 1
    return scheduled


def remember_live_read(name: str, payload: dict) -> None:
    """File *payload* as the fresh live read of *name* (the suite's own entry point)."""
    _live_cache[str(name)] = (time.monotonic(), dict(payload))


def forget_live_reads() -> None:
    """Empty the live-read cache (the suite's own entry point; a live process never needs it)."""
    _live_cache.clear()


def _published_password(server: Any) -> str:
    """The join password the PUBLIC SITE may print, or ``""``.

    Two conditions, both required: the server's ``servers.yaml`` entry carries
    ``show_web_passwords: true`` (absent means OFF), and the server actually holds a non-blank
    password. The Discord embed's own ``show_passwords`` is deliberately NOT read here — the two
    settings are independent, so one being on never publishes the other's value.
    """
    locals_ = getattr(server, "locals", None)
    if not isinstance(locals_, dict) or not locals_.get("show_web_passwords", False):
        return ""
    password = _settings(server).get("password")
    if not isinstance(password, str) or not password.strip():
        return ""
    return password


def _live_half(name: str, server: Any) -> dict:
    """The roster half of one fleet row: state, players, mission, options, address and clocks.

    Read from the process's own server object and NOTHING else — no statement, no RPC — which is
    what lets a page poll it as often as it likes. The historical half (``playtime``/``sorties``)
    comes from the database and belongs to :func:`server_list`.
    """
    mission = _mission_of(server)
    blue, red = _slots(server)
    status = _status_text(server)
    locals_ = getattr(server, "locals", None)
    return {
        "name": name,
        "status": status,
        "online": status in ONLINE_STATUSES,
        "locked": bool(_settings(server).get("password")),
        "password": _published_password(server),
        "players": _active_players(server),
        "max_players": _max_players(server),
        "mission": _text(getattr(mission, "name", None)) if mission is not None else "",
        "map": _text(getattr(mission, "map", None)) if mission is not None else "",
        "runtime": int(_number(getattr(mission, "mission_time", 0)) or 0) if mission is not None
        else None,
        "restart_in": _restart_seconds(server),
        "blue": blue,
        "red": red,
        "coalitions": bool(isinstance(locals_, dict) and locals_.get("coalitions")),
        "address": _address(server),
    }


def _server_row(name: str, server: Any, figures: dict) -> dict:
    """One fleet row: the live half from the roster, the historical half from ``mv_serverstats``."""
    return {**_live_half(name, server),
            "playtime": _number(figures.get("playtime")),
            "sessions": _number(figures.get("sessions")),
            "window": BOARD_WINDOW_LABEL}


def fleet_live(site: Any, live: Any = None) -> list[dict]:
    """The live half of the site's fleet rows, one per server, in the page's own order.

    No database and no RPC: the state, the players in slots, the mission, the options and the two
    clocks come from the process registry the dashboard reads. This is what the fleet page polls —
    every figure here changes within seconds, and none of it costs a query, so a visitor's browser
    may ask for it as often as the page likes.
    """
    registry = _live_servers(live)
    fleet = [_live_half(name, registry.get(name)) for name in _server_list(site)]
    fleet.sort(key=lambda row: (0 if row["online"] else 1, row["name"].lower()))
    return fleet


async def server_list(site: Any, pool: Any, live: Any = None) -> list[dict]:
    """One row per server of the site, up first and then by name — the fleet the page draws.

    The live half is the in-process roster the dashboard reads (state, players, mission, map,
    runtime, restart-in, lock); the historical half is ``mv_serverstats``' all-time
    playtime and session count, read in the SAME statement the site filter binds. A server with no
    recorded session is still a row, at zero.

    The historical half is cached like :func:`server_board`'s — one :data:`OVERVIEW_TTLS` window per
    (database, site, server set) — while the live half is read on every call.
    """
    names = _server_list(site)
    figures = await _board_figures(site, pool)
    registry = _live_servers(live)
    fleet = [_server_row(name, registry.get(name), figures.get(name, {})) for name in names]
    fleet.sort(key=lambda row: (0 if row["online"] else 1, row["name"].lower()))
    return fleet


async def server_detail(site: Any, pool: Any, live: Any = None, name: str = "") -> dict:
    """One server's inventory, or ``{"found": False}``.

    Built on :func:`server_list`, so the page's list and its detail can never disagree about a live
    figure, and a name that is not one of THIS site's servers answers not-found before anything is
    read — a group's server is never handed to another site's page.
    """
    wanted = str(name or "").strip()
    fleet = await server_list(site, pool, live)
    row = next((entry for entry in fleet if entry["name"] == wanted), None)
    if row is None:
        return {"found": False, "name": wanted}
    server = _live_servers(live).get(wanted)
    return {
        "found": True,
        "name": wanted,
        "server": row,
        "address": row["address"],
        "mission_clock": _mission_clock(_mission_of(server)),
        "limits": _limits(server),
        "dcs_version": _text(getattr(getattr(server, "node", None), "dcs_version", "")),
        "bot_version": _bot_version(server),
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# --------------------------------------------------------------------------- my statistics

async def my_statistics(site: Any, pool: Any, discord_id: Any, period: str = "quarter") -> dict:
    """The viewer's own figures: every UCID linked to *discord_id*, scoped to the site.

    The UCID union is read from ``players`` (a link lives per player, not per server), but only for
    UCIDs seen on the site's servers; every figure is then the pilot profile's own set, bound to
    those servers, plus the panels the public profile does not carry: the competitive rating with
    its recorded history, the pilot's campaigns (credits and badge), the pilot's place in the site's
    K/D cohort (:func:`pilot_standing`) and — when the ``missionstats`` plugin is loaded — the
    flights behind :func:`pilot_progress` for *period*. *period* is the bot's
    own period vocabulary; an unknown name resolves to ``all``. No linked UCID on the site answers
    ``found`` False with the profile's keys, and a site without the events table answers
    ``"progress": None`` instead of failing.
    """
    try:
        wanted = int(discord_id)
    except (TypeError, ValueError):
        wanted = -1
    empty = _empty_profile("")
    empty.update({"discord_id": wanted, "progress": None, "standing": None})
    if wanted <= 0:
        return empty
    async with pool.connection() as conn:
        linked = await _fetch_all(conn, _LINKED_BY_DISCORD_SQL,
                                  _params(site, discord_id=wanted))
        ucids = [str(row.get("ucid")) for row in linked if row.get("ucid")]
        if not ucids:
            return empty
        detail = await _pilot_detail(conn, site, ucids)
        rating = await _pilot_rating(conn, ucids[0])
        campaigns = await _campaigns(conn, site, ucids[0])
    progress = await pilot_progress(site, pool, ucids[0], period)
    standing = await pilot_standing(site, pool, ucids[0], period)
    return {
        "ucid": ucids[0],
        "name": "",
        "found": True,
        "discord_id": wanted,
        "rating": rating,
        "campaigns": campaigns,
        "progress": progress,
        "standing": standing,
        "ucids": [{"ucid": row.get("ucid"), "name": row.get("name") or ""} for row in linked],
        **detail,
    }


# --------------------------------------------------------------------------- pilot progress

#: The most buckets a progress panel draws, counting back from the newest one. A bar per week of a
#: whole year is 52 slivers on a phone, so the two longest periods switch to a monthly grain rather
#: than drawing narrower bars.
PROGRESS_BUCKETS = 26

#: The periods the progress panel buckets by MONTH. Every other period buckets by ISO week.
PROGRESS_MONTHLY_PERIODS = frozenset({"year", "all"})


def _mission_period_clause(period: Any) -> tuple[str, str]:
    """The period clause for a ``missionstats`` statement, and the name it resolved to.

    ``plugins.userstats.filter.MissionStatisticsFilter`` is the event table's own variant of the one
    period vocabulary (``/aar`` takes it as its period filter), so the site does not grow a second
    one. Its predicate names the bare column ``time``; this qualifies it, because the statement also
    joins ``missions``. Only the lowercase column name matches, so ``AT TIME ZONE`` is untouched.
    """
    from plugins.userstats.filter import MissionStatisticsFilter, PeriodFilter

    known = PeriodFilter.list(None)  # type: ignore[arg-type]
    wanted = str(period or "").strip().lower()
    if wanted not in known:
        wanted = "all"
    clause = MissionStatisticsFilter(wanted).filter(None)  # type: ignore[arg-type]
    return re.sub(r"\btime\b", "ms.time", clause), wanted


#: One pilot's own sortie events in the period, in the order the reconstruction needs them
#: (``ms.id``, not ``time``: two events can share a timestamp, and the reconstruction is a state
#: machine over the stream). The kill query is ``plugins.missionstats.reports.AAR._collect``'s,
#: filter for filter, so the page and the PDF count the same kills.
_PROGRESS_SORTIE_SQL = f"""
    SELECT ms.mission_id AS mission_id, ms.event AS event, ms.init_type AS init_type,
           ms.init_side AS init_side, ms.place AS place, ms.time AS time,
           m.mission_name AS mission_name, m.mission_theatre AS mission_theatre,
           m.server_name AS server_name
      FROM missionstats ms
      JOIN missions m ON m.id = ms.mission_id
     WHERE ms.init_id = %(ucid)s
       AND ms.event = ANY(%(events)s::text[])
       AND m.{SERVER_FILTER} AND {{period}}
     ORDER BY ms.id
"""

_PROGRESS_KILLS_SQL = f"""
    SELECT ms.time AS time
      FROM missionstats ms
      JOIN missions m ON m.id = ms.mission_id
     WHERE ms.init_id = %(ucid)s
       AND ms.init_id IS DISTINCT FROM ms.target_id
       AND ms.event = 'S_EVENT_KILL'
       AND ms.weapon != ms.init_type
       AND ms.target_cat IS NOT NULL
       AND ms.target_side != '0'
       AND m.{SERVER_FILTER} AND {{period}}
     ORDER BY ms.time
"""


def _bucket_of(moment: Any, monthly: bool) -> date | None:
    """The bucket a moment falls in: its ISO week's Monday, or the first of its month."""
    if not isinstance(moment, datetime):
        return None
    day = moment.date()
    return date(day.year, day.month, 1) if monthly else day - timedelta(days=day.weekday())


def _next_bucket(start: date, monthly: bool) -> date:
    """The bucket after *start*, on the same grain."""
    if not monthly:
        return start + timedelta(days=7)
    return date(start.year + start.month // 12, start.month % 12 + 1, 1)


def _bucket_starts(first: date, last: date, monthly: bool) -> list[date]:
    """Every bucket from *first* to *last* inclusive, oldest first, capped to the newest window.

    The empty buckets are kept on purpose: a week nobody flew is a gap in the chart, and dropping it
    would draw a steady line across a break in the record.
    """
    starts, cursor = [], first
    while cursor <= last:
        starts.append(cursor)
        cursor = _next_bucket(cursor, monthly)
    return starts[-PROGRESS_BUCKETS:]


def _rate(value: Any, total: Any) -> float | None:
    """*value* per *total* to two decimals; ``None`` when *total* is zero (no rate exists)."""
    try:
        whole = float(total or 0)
    except (TypeError, ValueError):
        return None
    if whole <= 0:
        return None
    return round(float(value or 0) / whole, 2)


#: How long one pilot's progress answer stands, in seconds. The read rebuilds the flights from the
#: event stream — two statements over the pilot's whole history plus the sortie reconstruction —
#: so a page view pays for it at most once per window.
PROGRESS_CACHE_TTL = 300.0

#: The most progress answers kept at once. A public site has many pilots and each key is one
#: pilot on one period of one site, so an unbounded cache would grow with the roster.
PROGRESS_CACHE_SIZE = 256

#: one cached progress answer per key: ``(monotonic stamp of the read's START, payload)``. The
#: payload is ``None`` for a database without the ``missionstats`` table — that is an answer, not a
#: failure: the probe is cached with it.
_progress_cache: dict[tuple[str, str, str, tuple[str, ...]], tuple[float, dict | None]] = {}
#: the build in flight per key, so views arriving together share one read instead of one each.
_progress_building: dict[tuple[str, str, str, tuple[str, ...]], Any] = {}


def _progress_key(site: Any, ucid: str, period: str) -> tuple[str, str, str, tuple[str, ...]]:
    """The cache key of one progress answer: the site, the pilot, the resolved period, the servers.

    Everything the answer depends on is in it. The server set is in it because the statements bind
    the site's own server names: the same pilot read on two sites is two different answers.
    """
    return (str(getattr(site, "key", "") or getattr(site, "name", "") or ""),
            ucid, period, tuple(_server_list(site)))


def _copy_progress(payload: dict | None) -> dict | None:
    """A caller's own copy of a cached answer: mutating it never changes a later answer."""
    return None if payload is None else copy.deepcopy(payload)


def _remember_progress(key: tuple[str, str, str, tuple[str, ...]], started: float,
                       payload: dict | None) -> None:
    """File *payload* as *key*'s answer, dropping the oldest entry once the cache is over its cap."""
    _progress_cache[key] = (started, payload)
    while len(_progress_cache) > PROGRESS_CACHE_SIZE:
        oldest = min(_progress_cache, key=lambda entry: _progress_cache[entry][0])
        _progress_cache.pop(oldest, None)


async def _build_progress(site: Any, pool: Any, ucid: str, period: str,
                          key: tuple[str, str, str, tuple[str, ...]]) -> dict | None:
    """Run one progress read for *key* and cache what it answered.

    The stamp is taken when the read STARTS, so a slow rebuild keeps its whole window after it
    lands instead of answering stale the moment it does. A read that raises caches nothing and
    leaves the key empty, so the next view retries it.
    """
    started = time.monotonic()
    try:
        answer = await _read_progress(site, pool, ucid, period)
    finally:
        _progress_building.pop(key, None)
    _remember_progress(key, started, answer)
    return answer


def forget_progress_reads() -> None:
    """Empty the progress cache (the suite's own entry point; a live process never needs it)."""
    _progress_cache.clear()
    _progress_building.clear()


async def pilot_progress(site: Any, pool: Any, ucid: Any, period: str = "quarter") -> dict | None:
    """One pilot's flights over time, reconstructed from the events of the site's servers.

    A sortie is a FLIGHT, so it cannot come from ``statistics``, where one row is a boarding of a
    slot: that row can hold two takeoff/landing pairs, and a pilot who sits on the ramp and leaves
    is a row with no flight in it. :func:`plugins.missionstats.aar.reconstruct_sorties` rebuilds
    them from the event stream — the same function the downloadable AAR PDF is built from — and
    calls each one ``RTB`` (came back), a loss (``LOSS_OUTCOMES``) or neither (left the slot, never
    finished). The three groups are disjoint and always add up to the sortie count.

    ``period`` is the bot's own vocabulary, resolved by :func:`_mission_period_clause`; the buckets
    are ISO weeks for ``month``/``quarter``/``halfyear`` and months for ``year``/``all``, capped to
    the newest :data:`PROGRESS_BUCKETS`.

    Answers ``None`` when the ``missionstats`` plugin's table is absent — the page then renders no
    progress panel at all, the way it renders no campaigns panel without the credit system.

    ``kd`` is kills per LOST sortie and is ``None`` when nothing was lost; ``return_rate`` is
    returned per sortie and ``None`` when no sortie was flown. Both are rates on purpose: a total
    only ever grows, so it says nothing about progress.

    THE ANSWER IS CACHED for :data:`PROGRESS_CACHE_TTL` seconds per (site, pilot, period, server
    set): the reconstruction walks the pilot's whole event stream, so a page view pays for it at
    most once per window. Views arriving together share the build already in flight rather than
    each firing the two statements, and every caller receives its own copy. An answer with no
    panel in it (the ``missionstats`` table is absent) is cached like any other; a read that RAISES
    is not cached, so the next view retries it.

    A blank ``ucid`` answers ``None`` and touches no statement.
    """
    wanted = str(ucid or "").strip()
    if not wanted:
        return None
    _, resolved = _mission_period_clause(period)
    key = _progress_key(site, wanted, resolved)
    entry = _progress_cache.get(key)
    if entry is not None and time.monotonic() - entry[0] < PROGRESS_CACHE_TTL:
        return _copy_progress(entry[1])
    build = _progress_building.get(key)
    if build is None or build.done():
        build = asyncio.ensure_future(_build_progress(site, pool, wanted, resolved, key))
        _progress_building[key] = build
    # shielded: a view that goes away does not cancel the build the others are waiting on
    return _copy_progress(await asyncio.shield(build))


async def _read_progress(site: Any, pool: Any, ucid: str, period: str) -> dict | None:
    """The progress read itself: the two statements and the sortie reconstruction.

    *period* arrives already resolved; resolving a known period again answers the same pair.
    """
    from plugins.missionstats import aar

    clause, resolved = _mission_period_clause(period)
    monthly = resolved in PROGRESS_MONTHLY_PERIODS
    params = _params(site, ucid=ucid, events=list(aar.SORTIE_EVENTS))
    async with pool.connection() as conn:
        if not await _table_exists(conn, "missionstats"):
            return None
        events = await _fetch_all(conn, _PROGRESS_SORTIE_SQL.format(period=clause), params)
        kills = await _fetch_all(conn, _PROGRESS_KILLS_SQL.format(period=clause), params)

    sorties, aborted = aar.reconstruct_sorties(events)
    returned = [sortie for sortie in sorties if sortie.recovered]
    lost = [sortie for sortie in sorties if sortie.lost]
    moments: list[datetime] = []
    for sortie in sorties:
        if isinstance(sortie.start, datetime):
            moments.append(sortie.start)
    for row in kills:
        if isinstance(row.get("time"), datetime):
            moments.append(row["time"])
    first = _bucket_of(min(moments), monthly) if moments else None
    last = _bucket_of(max(moments), monthly) if moments else None
    buckets = _bucket_starts(first, last, monthly) if first and last else []
    rows = {start: {"start": start.isoformat(), "sorties": 0, "returned": 0, "lost": 0, "kills": 0}
            for start in buckets}
    for sortie in sorties:
        where = _bucket_of(sortie.start, monthly)
        if where is None:
            continue
        bucket = rows.get(where)
        if bucket is None:
            continue
        bucket["sorties"] += 1
        bucket["returned"] += int(sortie.recovered)
        bucket["lost"] += int(sortie.lost)
    for row in kills:
        where = _bucket_of(row.get("time"), monthly)
        if where is None:
            continue
        bucket = rows.get(where)
        if bucket is not None:
            bucket["kills"] += 1
    return {
        "period": resolved,
        "grain": "month" if monthly else "week",
        "buckets": list(rows.values()),
        "sorties": len(sorties),
        "returned": len(returned),
        "lost": len(lost),
        "unfinished": len(sorties) - len(returned) - len(lost),
        "aborted": aborted,
        "kills": len(kills),
        "kd": _rate(len(kills), len(lost)),
        "return_rate": _rate(len(returned), len(sorties)),
    }


# ------------------------------------------------------- carrier qualifications
#
# THE CARRIER READS. ``plugins/greenieboard`` writes one ``traps`` row per LSO-graded pass, joined
# to ``missions`` for the site scope — the same join every other read uses. Nothing here writes,
# and a database without that plugin's table answers "no carrier data" instead of an error.
#
# THE GRADE VOCABULARY IS THE PLUGIN'S. A grade's colour and its points are read from
# ``plugins.greenieboard.const.GRADES`` (imported inside the functions, so this module carries no
# import-time edge into a plugin), never copied here. What this module declares is the RULES over
# that vocabulary: which grade is a perfect pass, which one is a cut, and every badge threshold.

#: the plugin table every carrier read takes its rows from.
CARRIER_TABLE = "traps"

#: the calendar days the board's grid covers, today last. UTC days, so two requests in the same
#: minute render the same grid whatever the host's timezone is.
#: how many traps the board draws per row — the axis keeps its first *CARRIER_BOARD_TRAPS* columns
#: rather than 200 that would need a scrollbar, so column 1 is each pilot's first pass on these
#: servers and the header never starts anywhere but at 1.
CARRIER_BOARD_TRAPS = 20

#: how many pilots the board draws, ranked first. A board is a leaderboard, not a dump of every
#: pilot the servers ever saw: this keeps the page bounded when a community numbers in the thousands,
#: and the rest of the roster is one search or one profile away.
CARRIER_BOARD_ROWS = 50

#: the fewest traps a pilot needs IN THE WINDOW to be ranked. It guards the average: three lucky
#: passes would otherwise top a board of two hundred, so a pilot under the floor is listed after
#: the ranked rows and marked unranked however good their average is.
CARRIER_RANK_FLOOR = 5

#: the traps ONE page of a pilot's history lists, newest first.
CARRIER_TRAP_PAGE_SIZE = 50

#: the largest trap sheet this module will hand out, in bytes. A sheet is a plotted PNG of a few
#: hundred kilobytes; anything past this is not a sheet this page serves, and the statement refuses
#: it inside the database rather than streaming it here to be measured.
CARRIER_SHEET_MAX_BYTES = 4 * 1024 * 1024

#: The six carrier badges, each a rule over the pilot's WHOLE trap history on this site:
#: ``(id, mark, figure, threshold)``. *mark* is the two-or-three characters the badge disc prints
#: (never translated — it is a glyph, not a word); the badge's NAME is the page's, which marks it for
#: translation. *figure* names a column of the achievement statement's answer — ``traps``,
#: ``perfect``, ``night`` (counts), ``wires`` (wires 1-4 each caught once) and ``streak`` (the
#: longest run of passes without a cut). The badge is earned at *threshold*, and the page prints what
#: is left until then.
CARRIER_ACHIEVEMENTS: tuple[tuple[str, str, str, int], ...] = (
    ("first", "1", "traps", 1),
    ("century", "100", "traps", 100),
    ("perfect", "OK", "perfect", 1),
    ("night", "N", "night", 10),
    ("wires", "4", "wires", 4),
    ("clean", "50", "streak", 50),
)

#: the wire numbers a carrier landing can catch; ``wire`` outside this range is not a caught wire.
CARRIER_WIRES = (1, 2, 3, 4)

#: The board's order as ONE expression list, shared by both carrier statements so the totals and the
#: passes are cut from the same ranking: ranked pilots (at least ``rank_floor`` traps) by average
#: points descending, then the unranked by trap count descending, the lower-cased name breaking
#: every tie, then the ucid. ``-1`` stands in for a pilot whose points are all NULL, which is where
#: the page's own figure puts them too.
_CARRIER_ORDER = f"""ORDER BY (COUNT(*) >= %(rank_floor)s) DESC,
          CASE WHEN COUNT(*) >= %(rank_floor)s
               THEN COALESCE(ROUND(AVG(t.points), 2), -1) END DESC NULLS LAST,
          CASE WHEN COUNT(*) < %(rank_floor)s THEN COUNT(*) END DESC NULLS LAST,
          LOWER(COALESCE(p.name, '')),
          t.player_ucid"""

#: One board row: the pilot's whole record on this site's servers (``{airframe}`` is the optional
#: narrow clause). ``perfect`` is bound as the grade id :func:`_perfect_grade` reads out of the
#: plugin's vocabulary. The statement carries the board's own order and stops at ``rows`` pilots,
#: so it never returns a pilot the page does not draw.
_CARRIER_BOARD_SQL = f"""
SELECT t.player_ucid AS ucid,
       COALESCE(p.name, '') AS name,
       COUNT(*) AS traps,
       AVG(t.points) AS average_points,
       COUNT(*) FILTER (WHERE t.grade = %(perfect)s) AS perfect,
       COUNT(*) FILTER (WHERE t.night) AS night,
       MAX(t.time) AS last_trap
  FROM traps t
  JOIN missions m ON m.id = t.mission_id
  LEFT JOIN players p ON p.ucid = t.player_ucid
 WHERE m.{SERVER_FILTER}{{airframe}}
 GROUP BY t.player_ucid, p.name
 {_CARRIER_ORDER}
 LIMIT %(rows)s
"""

#: The passes the grid draws: one row per pass of the pilots the board keeps, oldest first, each
#: carrying its ordinal in its pilot's own sequence and stopped at ``traps`` passes. The grid's
#: x-axis IS the number of traps — column *n* is the pilot's n-th pass on these servers — so the
#: ordering here is the axis, not a date bucket. The pilot set is the board's own cut, so a pilot
#: beyond the last drawn row contributes no pass.
_CARRIER_PASS_SQL = f"""
WITH board AS (
    SELECT t.player_ucid AS ucid
      FROM traps t
      JOIN missions m ON m.id = t.mission_id
      LEFT JOIN players p ON p.ucid = t.player_ucid
     WHERE m.{SERVER_FILTER}{{airframe}}
     GROUP BY t.player_ucid, p.name
     {_CARRIER_ORDER}
     LIMIT %(rows)s
), numbered AS (
    SELECT t.player_ucid AS ucid, t.time AS time, t.grade AS grade, t.night AS night,
           t.points AS points, t.wire AS wire, t.unit_type AS unit_type,
           ROW_NUMBER() OVER (PARTITION BY t.player_ucid ORDER BY t.time, t.id) AS ordinal
      FROM traps t
      JOIN missions m ON m.id = t.mission_id
      JOIN board b ON b.ucid = t.player_ucid
     WHERE m.{SERVER_FILTER}{{airframe}}
)
SELECT ucid, time, grade, night, points, wire, unit_type, ordinal
  FROM numbered
 WHERE ordinal <= %(traps)s
 ORDER BY ucid, ordinal
"""

#: The airframes the board can be narrowed to: every ``unit_type`` flown on this site's servers.
_CARRIER_AIRFRAME_SQL = f"""
SELECT DISTINCT t.unit_type AS unit_type
  FROM traps t
  JOIN missions m ON m.id = t.mission_id
 WHERE m.{SERVER_FILTER}
 ORDER BY 1
"""

#: One pilot's whole record in one row: the totals, and the four figures the badges are rules over.
#: ``last_cut`` is the run-length trick that makes the clean streak an aggregate — the row's position
#: minus the position of the last cut at or before it is the number of passes since that cut.
_CARRIER_RECORD_SQL = f"""
WITH ordered AS (
    SELECT t.grade AS grade, t.night AS night, t.points AS points, t.time AS time,
           t.wire AS wire, ROW_NUMBER() OVER (ORDER BY t.time, t.id) AS seq
      FROM traps t
      JOIN missions m ON m.id = t.mission_id
     WHERE m.{SERVER_FILTER}
       AND t.player_ucid = ANY(%(ucids)s::text[])
), marks AS (
    SELECT seq, grade,
           MAX(CASE WHEN grade = %(cut)s THEN seq END)
               OVER (ORDER BY seq ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS last_cut
      FROM ordered
)
SELECT (SELECT COUNT(*) FROM ordered) AS traps,
       (SELECT p.name FROM players p WHERE p.ucid = ANY(%(ucids)s::text[]) ORDER BY p.ucid
         LIMIT 1) AS name,
       (SELECT AVG(points) FROM ordered) AS average_points,
       (SELECT COUNT(*) FROM ordered WHERE grade = %(perfect)s) AS perfect,
       (SELECT COUNT(*) FROM ordered WHERE night) AS night,
       (SELECT MAX(time) FROM ordered) AS last_trap,
       (SELECT COUNT(DISTINCT wire) FROM ordered WHERE wire IN (1, 2, 3, 4)) AS wires,
       (SELECT COALESCE(MAX(CASE WHEN grade <> %(cut)s
                                 THEN seq - COALESCE(last_cut, 0) END), 0) FROM marks) AS streak
"""

#: One page of a pilot's passes, newest first, without the sheet bytes. Whether a pass carries a
#: sheet is NOT answered here: the sheet lookup is the page's own statement (:func:`trap_sheets`),
#: which binds the page's ids and the viewer's UCIDs once instead of annotating every row of a scan.
_CARRIER_TRAP_SQL = f"""
SELECT t.id AS id, t.time AS time, t.unit_type AS unit_type, t.grade AS grade,
       t.points AS points, t.wire AS wire, t.night AS night, t.comment AS comment
  FROM traps t
  JOIN missions m ON m.id = t.mission_id
 WHERE m.{SERVER_FILTER}
   AND t.player_ucid = ANY(%(ucids)s::text[])
 ORDER BY t.time DESC, t.id DESC
 LIMIT %(limit)s OFFSET %(offset)s
"""

#: Which of ONE page's passes carry a trap sheet the viewer may see: the page's ids and the viewer's
#: UCIDs in one statement. The ownership rule is the sheet route's own — the same site scope, the
#: same ``ANY(ucids)`` filter, a non-NULL sheet — so an id the viewer does not own matches no row and
#: answers as a pass with no sheet. The bytes themselves stay on the sheet route: a page of
#: thumbnails reads presence here and one image per address it printed.
_CARRIER_SHEETS_SQL = f"""
SELECT t.id AS id
  FROM traps t
  JOIN missions m ON m.id = t.mission_id
 WHERE m.{SERVER_FILTER}
   AND t.id = ANY(%(trap_ids)s::bigint[])
   AND t.player_ucid = ANY(%(ucids)s::text[])
   AND t.trapsheet IS NOT NULL
"""

#: One pass's sheet, filtered by BOTH the site and the pilot the caller must be. The size bound is
#: applied inside the statement, so an oversized value answers NULL instead of being transferred.
_CARRIER_SHEET_SQL = f"""
SELECT CASE WHEN octet_length(t.trapsheet) <= %(max_bytes)s THEN t.trapsheet END AS sheet
  FROM traps t
  JOIN missions m ON m.id = t.mission_id
 WHERE m.{SERVER_FILTER}
   AND t.id = %(trap_id)s
   AND t.player_ucid = ANY(%(ucids)s::text[])
   AND t.trapsheet IS NOT NULL
"""


def _trap_ids(value: Any) -> list[int]:
    """The pass ids of *value* as sorted ints; anything that is not one is left out."""
    ids: set[int] = set()
    for item in (value if isinstance(value, (list, tuple, set, frozenset)) else (value,)):
        try:
            ids.add(int(item))
        except (TypeError, ValueError):
            continue
    return sorted(ids)


async def trap_sheets(conn: Any, site: Any, trap_ids: Any, ucid: Any) -> set[int]:
    """The ids among *trap_ids* whose pass carries a sheet *ucid* owns on this site's servers.

    ONE statement for a whole page of rows, whatever the page's length, on the caller's own
    connection: it binds the page's ids and the whole UCID array a signed-in viewer owns, so a page
    of fifty thumbnails costs one read instead of fifty plus a probe each. ``ucid`` is the ownership
    filter (:func:`trap_sheet`'s), so an id the viewer does not own, a pass of another site's server
    and a NULL sheet all answer as absent — never as an error.
    """
    ids = _trap_ids(trap_ids)
    owners = _ucid_list(ucid)
    if not ids or not owners:
        return set()
    rows = await _fetch_all(conn, _CARRIER_SHEETS_SQL, _params(site, trap_ids=ids, ucids=owners))
    return {int(row["id"]) for row in rows if row.get("id") is not None}


def _grade_specs() -> dict[str, dict]:
    """``plugins.greenieboard.const.GRADES``, the one grade vocabulary — imported where it is used.

    ``{}`` on a build without that plugin: a read then counts no perfect pass and no cut, which is
    the honest answer for a database that carries no carrier table either, and never an exception on
    the way to the page that prints one sentence.
    """
    try:
        from plugins.greenieboard.const import GRADES
    except ImportError:
        return {}
    return dict(GRADES)


def _perfect_grade(specs: dict[str, dict] | None = None) -> str:
    """The grade id that counts as a perfect pass: the one carrying GRADES' highest rating."""
    grades = _grade_specs() if specs is None else specs
    rated = {key: float(spec["rating"]) for key, spec in grades.items() if "rating" in spec}
    return max(rated, key=lambda key: rated[key]) if rated else ""


def _cut_grade(specs: dict[str, dict] | None = None) -> str:
    """The grade id that counts as a cut: the rated grade worth zero points."""
    grades = _grade_specs() if specs is None else specs
    for key, spec in grades.items():
        if "rating" in spec and not float(spec["rating"]):
            return key
    return ""


def _ucid_list(value: Any) -> list[str]:
    """One UCID or a collection of them as a list of non-empty strings.

    A pilot's record is keyed by UCID; a signed-in viewer may own several (one Discord link, two
    player rows), so every carrier statement binds an ARRAY and a single UCID is simply a list of
    one. That keeps one statement shape for both callers.
    """
    if value is None or isinstance(value, (bytes, str, int)):
        items = [value]
    else:
        try:
            items = list(value)
        except TypeError:
            items = [value]
    return [str(item).strip() for item in items if str(item).strip()]


def _airframe_clause(airframe: str | None) -> str:
    """The bare ``AND`` clause that narrows a statement to one airframe, or nothing for all."""
    return " AND t.unit_type = %(airframe)s" if airframe else ""


def _carrier_pass(row: dict) -> dict:
    """One pass as the grid draws it: its grade, its night mark, its points, and what the cell's
    tooltip needs — the day it was flown, and the wire it caught."""
    wire = row.get("wire")
    return {"grade": str(row.get("grade") or ""), "night": bool(row.get("night")),
            "points": _number(row.get("points")), "time": _stamp(row.get("time")),
            "wire": _number(wire) if wire is not None else None,
            "ordinal": _number(row.get("ordinal"))}


def _carrier_row(row: dict) -> dict:
    """One board entry from the totals statement's row, with the ranking rule applied.

    The floor counts the pilot's WHOLE record on this site's servers: no pass of theirs is outside
    a window, so a pilot cannot be listed as unranked over a quiet month.
    """
    try:
        recorded = int(row.get("traps") or 0)
    except (TypeError, ValueError):
        recorded = 0
    average = row.get("average_points")
    return {
        "ucid": str(row.get("ucid") or ""),
        "name": str(row.get("name") or ""),
        "traps": _number(row.get("traps")),
        "average_points": round(float(average), 2) if average is not None else None,
        "perfect": _number(row.get("perfect")),
        "night": _number(row.get("night")),
        "last_trap": _stamp(row.get("last_trap")),
        "ranked": recorded >= CARRIER_RANK_FLOOR,
        "passes": [],
    }


async def carrier_available(site: Any, pool: Any) -> bool:
    """Whether this database carries the carrier plugin's ``traps`` table.

    A PROBE, not a figure: a page uses it to decide whether to draw its carrier section at all, and
    it answers ``False`` — never an error — on an install without the GreenieBoard plugin.
    """
    async with pool.connection() as conn:
        return await _table_exists(conn, CARRIER_TABLE)


async def carrier_board(site: Any, pool: Any,
                        airframe: str | None = None) -> dict | None:
    """The carrier board: every pilot's record and one grid column per TRAP.

    Each pilot entry carries its WHOLE record on this site's servers — ``traps``, the average
    points, the perfect and night counts, the newest trap — and that record is what
    :data:`CARRIER_RANK_FLOOR` guards.

    The grid's x-axis is the NUMBER OF TRAPS, not a calendar: column *n* is a pilot's n-th pass on
    these servers, oldest on the left, so two pilots side by side show the same ordinal rather than
    the same day, and a quiet month never opens a hole in the grid. ``passes`` on each entry is that
    pilot's own sequence, oldest first, one entry per column; a pilot whose sequence is shorter than
    the board's widest leaves the cells at the END blank. The columns stop at
    :data:`CARRIER_BOARD_TRAPS` so the board never needs a horizontal scrollbar.

    BOTH cuts are the statements' own: :data:`_CARRIER_BOARD_SQL` carries the board's order and
    answers at most :data:`CARRIER_BOARD_ROWS` pilots, :data:`_CARRIER_PASS_SQL` keeps the passes of
    exactly those pilots and answers at most :data:`CARRIER_BOARD_TRAPS` of each. Nothing read here is
    thrown away, so the cost follows what the page draws rather than the site's whole trap history,
    and ``pilots`` arrives in the statement's own order.

    Answers ``None`` when the ``traps`` table is absent — the page then prints one sentence instead
    of an empty grid, and never infers its own visibility from the database.
    """
    clause = _airframe_clause(airframe)
    scope = _params(site, rank_floor=CARRIER_RANK_FLOOR, rows=CARRIER_BOARD_ROWS,
                    **({"airframe": airframe} if airframe else {}))
    async with pool.connection() as conn:
        if not await _table_exists(conn, CARRIER_TABLE):
            return None
        totals = await _fetch_all(conn, _CARRIER_BOARD_SQL.format(airframe=clause),
                                  {**scope, "perfect": _perfect_grade()})
        passes = await _fetch_all(conn, _CARRIER_PASS_SQL.format(airframe=clause),
                                  {**scope, "traps": CARRIER_BOARD_TRAPS})
        airframes = await _fetch_all(conn, _CARRIER_AIRFRAME_SQL, _params(site))
    rows = {str(row.get("ucid") or ""): _carrier_row(row) for row in totals}
    for row in passes:
        entry = rows.get(str(row.get("ucid") or ""))
        if entry is not None:
            entry["passes"].append(_carrier_pass(row))
    ordered = list(rows.values())
    return {
        "columns": max((len(row["passes"]) for row in ordered), default=0),
        "airframes": [str(row.get("unit_type") or "") for row in airframes
                      if str(row.get("unit_type") or "")],
        "pilots": ordered,
        "totals": {
            "traps": sum(int(row["traps"] or 0) for row in ordered),
            "pilots": len(ordered),
            "perfect": sum(int(row["perfect"] or 0) for row in ordered),
            "night": sum(int(row["night"] or 0) for row in ordered),
        },
    }


async def carrier_record(site: Any, pool: Any, ucid: Any,
                         offset: Any = 0) -> dict | None:
    """One pilot's carrier record on this site's servers, or ``None`` without the plugin's table.

    ``None`` is the INSTALL-level fact and only that: this database carries no ``traps`` table, so
    the page draws no carrier band at all. A pilot the site knows but who has not trapped here
    answers a record whose ``totals.traps`` is ``0`` and whose ``traps`` list is empty — the caller
    prints its own sentence instead of hiding the band.

    ``totals`` are the whole record's; ``traps`` is ONE page of it —
    :data:`CARRIER_TRAP_PAGE_SIZE` rows, newest first, without the sheet bytes. ``achievements`` are
    the six badges of :data:`CARRIER_ACHIEVEMENTS`, each earned or pending, computed over the WHOLE
    history in the same statement as the totals. ``truncated`` says whether another page follows.

    ONE connection for the whole answer, and ONE probe: the trap list does not annotate its rows
    with sheet presence, :func:`trap_sheets` answers that for the page's ids in one statement, bound
    to the viewer's own UCIDs (``has_sheet`` per row comes from it). The sheet BYTES are never read
    here — they belong to the sheet route, one image per address the page printed.
    """
    wanted = _ucid_list(ucid)
    if not wanted:
        return {}
    start = _offset(offset)
    async with pool.connection() as conn:
        if not await _table_exists(conn, CARRIER_TABLE):
            return None
        answer = await _fetch_one(conn, _CARRIER_RECORD_SQL,
                                  _params(site, ucids=wanted, perfect=_perfect_grade(),
                                          cut=_cut_grade()))
        traps = await _fetch_all(conn, _CARRIER_TRAP_SQL,
                                 _params(site, ucids=wanted, limit=CARRIER_TRAP_PAGE_SIZE,
                                         offset=start))
        sheets = await trap_sheets(conn, site, [row.get("id") for row in traps], wanted)
    average = answer.get("average_points")
    return {
        "ucid": wanted[0] if len(wanted) == 1 else "",
        "name": str(answer.get("name") or ""),
        "totals": {
            "traps": _number(answer.get("traps")),
            "perfect": _number(answer.get("perfect")),
            "night": _number(answer.get("night")),
            "average_points": round(float(average), 2) if average is not None else None,
            "last_trap": _stamp(answer.get("last_trap")),
        },
        "traps": [{
            "id": _number(row.get("id")),
            "time": _stamp(row.get("time")),
            "unit_type": str(row.get("unit_type") or ""),
            "grade": str(row.get("grade") or ""),
            "points": _number(row.get("points")),
            "wire": _number(row.get("wire")) if row.get("wire") is not None else None,
            "night": bool(row.get("night")),
            "comment": str(row.get("comment") or ""),
            "has_sheet": _number(row.get("id")) in sheets,
        } for row in traps],
        "achievements": [{
            "id": ident,
            "mark": mark,
            "earned": int(_number(answer.get(figure))) >= need,
            "have": int(_number(answer.get(figure))),
            "need": need,
        } for ident, mark, figure, need in CARRIER_ACHIEVEMENTS],
        "page": start // CARRIER_TRAP_PAGE_SIZE + 1,
        "truncated": len(traps) >= CARRIER_TRAP_PAGE_SIZE
                     and start + CARRIER_TRAP_PAGE_SIZE < int(_number(answer.get("traps"))),
    }


async def trap_sheet(site: Any, pool: Any, trap_id: Any, ucid: Any) -> bytes | None:
    """The trap sheet image of one pass *ucid* flew on this site's servers, or ``None``.

    ``ucid`` is REQUIRED and is the ownership filter, not a lookup: the statement matches the trap's
    own pilot, so a caller holding somebody else's trap id reaches no row and no bytes are read for
    it. It takes one UCID or the whole list a signed-in viewer owns (``_ucid_list``). A trap of another site matches no row either (the same ``missions`` join), a NULL sheet
    matches no row, and a sheet larger than :data:`CARRIER_SHEET_MAX_BYTES` is refused INSIDE the
    database — the oversized value is never transferred here.
    """
    owners = _ucid_list(ucid)
    if not owners:
        return None
    try:
        wanted = int(trap_id)
    except (TypeError, ValueError):
        return None
    async with pool.connection() as conn:
        if not await _table_exists(conn, CARRIER_TABLE):
            return None
        row = await _fetch_one(conn, _CARRIER_SHEET_SQL,
                               _params(site, trap_id=wanted, ucids=owners,
                                       max_bytes=CARRIER_SHEET_MAX_BYTES))
    sheet = row.get("sheet")
    return bytes(sheet) if isinstance(sheet, (bytes, bytearray, memoryview)) else None


# ------------------------------------------------------------------- tacview replays
#
# THE REPLAY READS. ``services/tacview`` (the Tacview service) writes one ``tacview_recordings`` row
# per exported ACMI file and one ``tacview_aircraft`` row per aircraft in it; nothing here writes.
# Every statement is scoped by the recording's ``server_name`` — the same rule every other read
# applies — and never by ``node_name``: one node can serve several instances, and which node holds a
# file is the download route's business, not the site's.
#
# A DATABASE WITHOUT THE INDEX ANSWERS ``None``. The tables belong to the tacview plugin's own
# schema, so an installation that never loaded it has neither; the probe is the same ``to_regclass``
# one the carrier reads use, and the page renders its empty state rather than an error.

#: the plugin table every replay read takes its recordings from.
REPLAYS_TABLE = "tacview_recordings"

#: The plugin table a recording's checkpoints live in. An install that has not run the migration has
#: no such table, and every clip then takes its from-zero pass instead.
CHECKPOINTS_TABLE = "tacview_checkpoints"

#: The recordings ONE page of the list holds. A recording is a whole sortie's file, so a page is
#: smaller than the pilot directory's — twenty-five rows are already a season's evenings.
REPLAY_PAGE_SIZE = 25

#: The moment a recording was made, as the list prints it: the wall clock, ``recording_time``, for
#: every file that carries one. ``reference_time`` is only the fallback — it is the recording's own
#: time zero, which in a mission that ships its own date is that mission's clock, not the evening the
#: sortie flew. Ordering, the day filters and the printed date all use this one expression.
REPLAY_RECORDED_AT = "COALESCE(r.recording_time, r.reference_time)"

#: the columns one recording row carries on the list and the detail page alike. ``aircraft`` is the
#: count of that recording's own rows, read for the page's rows only through the recording's index.
_REPLAY_COLUMNS = """
       r.id, r.node_name, r.server_name, r.path, r.size, r.duration, r.title,
       r.reference_time, r.recording_time, r.data_source, r.data_recorder,
       (SELECT COUNT(*) FROM tacview_aircraft a WHERE a.recording_id = r.id) AS aircraft
"""

#: The page's list statement. The scope is the recording's server; the filters are optional
#: fragments a caller appends (:func:`_replay_terms`). NO window function: a ``COUNT(*) OVER ()``
#: here makes the executor read EVERY filtered recording before the ``LIMIT`` can answer a page — on
#: a 60k-recording library that is seconds per page load, and it also forces the per-row aircraft
#: probe. The total is a SEPARATE statement (:data:`_REPLAY_COUNT_SQL`), so the page's rows come back
#: in milliseconds and only the figure costs a scan.
_REPLAY_LIST_SQL = """
SELECT {columns}
  FROM tacview_recordings r
 WHERE {scope}
{terms}
 ORDER BY {recorded_at} DESC, r.id DESC
 LIMIT %(limit)s OFFSET %(offset)s
"""

#: The total of the FILTERED set, for the page's "N recordings" line and its page links. Its own
#: statement, on the SAME connection the list used, so paging never needs a second acquisition.
_REPLAY_COUNT_SQL = """
SELECT COUNT(*) AS total
  FROM tacview_recordings r
 WHERE {scope}
{terms}
"""

#: The site scope of a REPLAY row. A recording exported into a directory several instances share
#: carries no ``server_name`` — the service cannot attribute that file to one server — so those rows
#: are part of the site's library instead of being dropped by the equality filter. The explicit
#: ``server`` filter never matches them: it names one server, and they belong to none.
REPLAY_SCOPE = "(r.server_name = ANY(%(servers)s::text[]) OR r.server_name IS NULL)"

#: One recording of this site's servers, by its own id. ``r.root`` is part of the DETAIL read only:
#: the download route joins it to the stored relative ``path`` to name the file, while the list has no
#: use for a server's own directory and never carries it.
#:
#: The detail read also answers the two inputs of the page's clip-offer rule: ``has_checkpoint`` (this
#: recording has one stored checkpoint, so its clip resumes instead of scanning the file from frame
#: zero) and ``checkpoints_indexed`` (the table holds a row at all). One more column on the same row —
#: the first is a primary-key lookup, the second an uncorrelated ``EXISTS`` PostgreSQL evaluates once.
_REPLAY_DETAIL_SQL = f"""
SELECT {_REPLAY_COLUMNS.strip()}, r.root,
       EXISTS (SELECT 1 FROM {CHECKPOINTS_TABLE} c WHERE c.recording_id = r.id) AS has_checkpoint,
       EXISTS (SELECT 1 FROM {CHECKPOINTS_TABLE}) AS checkpoints_indexed
  FROM tacview_recordings r
 WHERE r.id = %(recording_id)s
   AND {REPLAY_SCOPE}
"""

#: The detail read on an install whose database has no checkpoint table (the plugin never migrated
#: it). The two clip-offer columns answer FALSE without naming a table that does not exist, so the
#: page keeps offering every clip it offers today.
_REPLAY_DETAIL_NO_CHECKPOINTS_SQL = f"""
SELECT {_REPLAY_COLUMNS.strip()}, r.root,
       FALSE AS has_checkpoint,
       FALSE AS checkpoints_indexed
  FROM tacview_recordings r
 WHERE r.id = %(recording_id)s
   AND {REPLAY_SCOPE}
"""

#: One recording's aircraft, in the order they were created — the order the ACMI declares them.
_REPLAY_AIRCRAFT_SQL = """
SELECT a.object_id, a.type, a.name, a.pilot, a.group_name, a.created_offset, a.deleted_offset
  FROM tacview_aircraft a
 WHERE a.recording_id = %(recording_id)s
 ORDER BY a.created_offset, a.object_id
"""

#: One aircraft row of a recording THIS SITE holds, by its own Tacview object id. The join to the
#: recording carries the site scope, so a row of another community's server answers no row at all.
_REPLAY_FLIGHT_SQL = f"""
SELECT a.object_id, a.pilot, a.created_offset, a.deleted_offset
  FROM tacview_aircraft a
  JOIN tacview_recordings r ON r.id = a.recording_id
 WHERE a.recording_id = %(recording_id)s
   AND a.object_id = %(object_id)s
   AND {REPLAY_SCOPE}
"""

#: One recording's nearest checkpoint at or before a window's start. The JOIN to the recording carries
#: the site scope, so a checkpoint of another community's server answers no row at all — the same rule
#: :data:`_REPLAY_FLIGHT_SQL` applies to an aircraft. The state a row holds is the state BEFORE the
#: frame it names, so resuming there replays at most one checkpoint interval.
_REPLAY_CHECKPOINT_SQL = f"""
SELECT c.state, c.source_size, c.source_fingerprint
  FROM {CHECKPOINTS_TABLE} c
  JOIN tacview_recordings r ON r.id = c.recording_id
 WHERE c.recording_id = %(recording_id)s
   AND c.offset_seconds <= %(start)s
   AND {REPLAY_SCOPE}
 ORDER BY c.offset_seconds DESC
 LIMIT 1
"""


#: The two tables a viewer's pilot names live in: ``players`` holds the name in use and
#: ``players_hist`` every name that UCID flew under. Both belong to the mission plugin.
_REPLAY_NAMES_TABLES: tuple[str, ...] = ("players", "players_hist")

#: Every distinct name the UCIDs flew under, lower-cased for the comparison against ``pilot``.
_REPLAY_NAMES_SQL = """
SELECT DISTINCT LOWER(p.name) AS name
  FROM (SELECT name FROM players WHERE ucid = ANY(%(ucids)s::text[])
        UNION
        SELECT name FROM players_hist WHERE ucid = ANY(%(ucids)s::text[])) p
 WHERE p.name IS NOT NULL AND p.name <> ''
"""


def _replay_terms(site: Any, *, pilot: Any, server: Any, date_from: Any, date_to: Any,
                  pilots: Any, ucids: Any = None) -> tuple[list[str], dict[str, Any]]:
    """The optional WHERE fragments of the list statement and the parameters they bind.

    *pilot* is a contains term on an aircraft row's pilot (lower-cased and matched with ``STRPOS``,
    so a name carrying ``%`` or ``_`` narrows on those characters and not on the pattern syntax).
    *ucids* / *pilots* are the "my tacviews" narrowing of a signed-in viewer: an aircraft row whose
    ``player_ucid`` is one of the viewer's UCIDs matches, and the name set is the fallback for the
    rows that carry no UCID at all — a recording indexed before the names could be resolved. *server*
    is one of the site's own server names. *date_from* / *date_to* are inclusive UTC days on the
    moment the recording was made (:data:`REPLAY_RECORDED_AT`) — the day the page prints, so a
    filter never admits a row that shows outside the range.
    """
    terms: list[str] = []
    params: dict[str, Any] = {}
    wanted = str(server or "").strip()
    if wanted:
        terms.append("AND r.server_name = %(server)s")
        params["server"] = wanted
    if date_from is not None:
        terms.append(f"AND {REPLAY_RECORDED_AT} >= %(since)s")
        params["since"] = date_from
    if date_to is not None:
        terms.append(f"AND {REPLAY_RECORDED_AT} < %(until)s")
        params["until"] = datetime.combine(date_to, datetime.min.time()) + timedelta(days=1)
    text = str(pilot or "").strip()
    if text:
        # STRPOS, not LIKE: the term is a plain contains match, so no metacharacter of the pattern
        # syntax can change what it matches and the value needs no escaping
        terms.append("AND EXISTS (SELECT 1 FROM tacview_aircraft a\n"
                     "                WHERE a.recording_id = r.id\n"
                     "                  AND STRPOS(LOWER(a.pilot), %(pilot)s) > 0)")
        params["pilot"] = text.lower()
    names = sorted({str(name).strip().lower() for name in (pilots or ()) if str(name).strip()})
    own = sorted({str(ucid).strip() for ucid in (ucids or ()) if str(ucid).strip()})
    if names or own:
        matches: list[str] = []
        if own:
            matches.append("a.player_ucid = ANY(%(ucids)s::text[])")
            params["ucids"] = own
        if names:
            matches.append("(a.player_ucid IS NULL AND LOWER(a.pilot) = ANY(%(pilots)s::text[]))")
            params["pilots"] = names
        terms.append("AND EXISTS (SELECT 1 FROM tacview_aircraft a\n"
                     "                WHERE a.recording_id = r.id\n"
                     f"                  AND ({' OR '.join(matches)}))")
    return terms, params


async def replay_recordings(site: Any, pool: Any, *, pilot: Any = None, server: Any = None,
                            date_from: Any = None, date_to: Any = None, pilots: Any = None,
                            ucids: Any = None, offset: Any = 0,
                            limit: int = REPLAY_PAGE_SIZE) -> dict | None:
    """One page of the site's replays, newest first, with the total of the filtered set.

    ``None`` on a database without the index (the tacview plugin never wrote here): the page then
    renders its empty state instead of reporting a failure. An empty answer is ``{"rows": [], ...}``
    with ``total`` 0 — a site whose servers never exported a recording, which is not an error.

    TWO statements, ONE connection: the page's rows (:data:`_REPLAY_LIST_SQL`, no window function, so
    the ``LIMIT`` really stops early) and then the filtered total (:data:`_REPLAY_COUNT_SQL`, whose
    scan is the only expensive half — see the constant for why it must not ride on the list).
    """
    columns = _REPLAY_COLUMNS.strip()
    page_offset = _offset(offset)
    size = max(int(limit), 1)
    terms, extra = _replay_terms(site, pilot=pilot, server=server, date_from=date_from,
                                 date_to=date_to, pilots=pilots, ucids=ucids)
    where = {"scope": REPLAY_SCOPE, "terms": "\n".join(terms)}
    statement = _REPLAY_LIST_SQL.format(columns=columns, recorded_at=REPLAY_RECORDED_AT, **where)
    counted = _REPLAY_COUNT_SQL.format(**where)
    async with pool.connection() as conn:
        if not await _table_exists(conn, REPLAYS_TABLE):
            return None
        rows = await _fetch_all(conn, statement,
                                _params(site, limit=size, offset=page_offset, **extra))
        total_row = await _fetch_one(conn, counted, _params(site, **extra))
    total = int(total_row.get("total") or 0)
    return {"rows": _plain(rows), "total": total, "offset": page_offset, "limit": size}


#: The pilot names the filter box offers, most-flown first. A contains match on the name — the same
#: comparison the list's own ``pilot`` term makes — so a suggestion always narrows the list it came
#: from. ``DISTINCT`` is not needed at this level: the GROUP BY already answers one row per name.
_REPLAY_PILOT_SQL = f"""
SELECT a.pilot AS name, COUNT(*) AS hits
  FROM tacview_aircraft a
  JOIN tacview_recordings r ON r.id = a.recording_id
 WHERE {REPLAY_SCOPE}
   AND a.pilot IS NOT NULL
   AND a.pilot <> ''
   AND STRPOS(LOWER(a.pilot), %(q)s) > 0
 GROUP BY a.pilot
 ORDER BY COUNT(*) DESC, LOWER(a.pilot) ASC
 LIMIT %(limit)s
"""


async def replay_pilots(site: Any, pool: Any, query: Any, *, limit: int = 25) -> list[dict]:
    """The pilot names of this site's recordings that contain *query*, most-flown first.

    The filter box's suggestions: the same contains comparison the list's ``pilot`` term makes, so a
    name offered here always narrows the list it came from. A name is data from a recording, not a
    player row — a pilot who flew under a name the players table never saw is still offered, because
    the list would still find their flights.

    An empty query answers nothing: a blank box lists every pilot this site has ever recorded.
    """
    term = str(query or "").strip().lower()
    if not term:
        return []
    async with pool.connection() as conn:
        if not await _table_exists(conn, REPLAYS_TABLE):
            return []
        rows = await _fetch_all(conn, _REPLAY_PILOT_SQL,
                                _params(site, q=term, limit=max(int(limit), 1)))
    return [{"name": str(row.get("name") or ""), "hits": _number(row.get("hits"))}
            for row in rows if str(row.get("name") or "").strip()]


async def replay_recording(site: Any, pool: Any, recording_id: Any) -> dict | None:
    """One recording of the site's servers with its aircraft, or ``None``.

    ``None`` answers a recording of another site's servers (the recorded rule), an id that names no
    row, and a database without the index — the three cases the detail page turns into its own
    not-found document.

    The answer also carries the clip-offer inputs the page does not read from a recording row of its
    own: the recording's ``has_checkpoint`` column (on the detail row) and ``checkpoints_indexed``
    (whether the checkpoint table holds any row at all). Both are ``False`` on an install whose
    database has no checkpoint table, so the page keeps offering every clip it offers today.
    """
    try:
        wanted = int(recording_id)
    except (TypeError, ValueError):
        return None
    async with pool.connection() as conn:
        if not await _table_exists(conn, REPLAYS_TABLE):
            return None
        checkpoints = await _table_exists(conn, CHECKPOINTS_TABLE)
        statement = _REPLAY_DETAIL_SQL if checkpoints else _REPLAY_DETAIL_NO_CHECKPOINTS_SQL
        row = await _fetch_one(conn, statement, _params(site, recording_id=wanted))
        if not row:
            return None
        aircraft = await _fetch_all(conn, _REPLAY_AIRCRAFT_SQL, {"recording_id": wanted})
    recording = _plain([row])[0]
    indexed = bool(recording.pop("checkpoints_indexed", False))
    recording["has_checkpoint"] = bool(recording.get("has_checkpoint"))
    return {"recording": recording, "aircraft": _plain(aircraft),
            "checkpoints_indexed": indexed}


async def replay_aircraft(site: Any, pool: Any, recording_id: Any, object_id: Any) -> dict | None:
    """One aircraft row of a recording this site holds: its pilot and its offsets, or ``None``.

    ``None`` answers an object id the recording does not carry, a recording of another site's
    servers (the join carries the scope), a database without the index, and an id that is not an
    integer — every case the download route turns into its not-found document.
    """
    try:
        recording = int(recording_id)
        flight = int(object_id)
    except (TypeError, ValueError):
        return None
    async with pool.connection() as conn:
        if not await _table_exists(conn, REPLAYS_TABLE):
            return None
        row = await _fetch_one(conn, _REPLAY_FLIGHT_SQL,
                               _params(site, recording_id=recording, object_id=flight))
    return _plain([row])[0] if row else None


async def replay_checkpoint(site: Any, pool: Any, recording_id: Any,
                            start: Any) -> dict | None:
    """The nearest stored checkpoint at or before *start* of a recording THIS SITE holds.

    *start* is the clip's window start — the aircraft's ``created_offset`` less the clip's own
    margin — and the answer is the row the trim resumes from: the packed object state under
    ``payload``, and the file identity (``source_size``, ``source_fingerprint``) the reader checks
    before it trusts it.

    ``None`` is a STATE, not a failure: a window that starts before the recording's first checkpoint,
    a recording of another site's servers (the join carries the scope), an identifier that is not a
    number, a database without the replay index, and an install that has not migrated the checkpoint
    table every one of them answer nothing, and the clip then takes its from-zero pass. A clip's
    bytes never depend on this read.
    """
    try:
        recording = int(recording_id)
        offset = float(start)
    except (TypeError, ValueError):
        return None
    if not _checkpoints_wanted():
        return None
    async with pool.connection() as conn:
        if not await _table_exists(conn, CHECKPOINTS_TABLE):
            return None
        row = await _fetch_one(conn, _REPLAY_CHECKPOINT_SQL,
                               _params(site, recording_id=recording, start=offset))
    if not row or not row.get("state"):
        return None
    return {"payload": bytes(row["state"]),
            "source_size": row.get("source_size"),
            "source_fingerprint": str(row.get("source_fingerprint") or "")}


def _checkpoints_wanted() -> bool:
    """Whether this process's Tacview index sets any checkpoint interval above zero.

    ``index.checkpoint_minutes: 0`` records none, so there is nothing to look for and the statement
    is not run — an operator who switched the feature off pays no read per clip. A process that does
    not host the Tacview service cannot know the setting and does ask: one indexed SELECT, which
    answers no row on such an install.
    """
    try:
        from core import ServiceRegistry
        from services.tacview.service import TacviewService, roots

        service = ServiceRegistry.get(TacviewService)
        if service is None:
            return True
        settings = getattr(service, "locals", None)
        if not settings:
            return True
        node = service.node
        configured = roots(settings, node.name, node.locals, node.instances)
    except Exception:      # an unreadable setting never costs a clip its checkpoint
        return True
    return any(find.checkpoint_minutes > 0 for find in configured)


async def replay_pilot_names(site: Any, pool: Any, discord_id: Any) -> list[str]:
    """Every name a signed-in viewer's UCIDs flew under, lower-cased, in a stable order.

    The names come from ``players`` (the name in use) UNION ``players_hist`` (the names it replaced),
    and the UCIDs come from :func:`my_ucids` — already narrowed to this site's servers. An empty list
    is the answer for an anonymous viewer, one who never flew here, and a database without either
    table: the page renders no "mine" control at all in that last case.
    """
    async with pool.connection() as conn:
        for table in _REPLAY_NAMES_TABLES:
            if not await _table_exists(conn, table):
                return []
    ucids = await my_ucids(site, pool, discord_id)
    if not ucids:
        return []
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _REPLAY_NAMES_SQL, {"ucids": ucids})
    return sorted({str(row.get("name")) for row in rows if row.get("name")})



# ---------------------------------------------------------------- squadron applications
#
# An application is NOT a server-scoped figure: it belongs to a squadron and to one pilot, and the
# squadron is resolved through :func:`squadron_detail`, which already answers ``None`` for a squadron
# this site does not carry. That resolution is the scope, so these statements carry no
# ``SERVER_FILTER`` — see EXEMPT_STATEMENTS, which states the same reason.

_SQUADRON_APPLICATION_MINE_SQL = """
SELECT a.id AS id, a.status AS status, a.message AS message, a.created_at AS created_at,
       a.decided_at AS decided_at, a.decision_note AS decision_note, a.decided_by_ucid AS decided_by
  FROM squadron_applications a
 WHERE a.squadron_id = %(squadron_id)s
   AND a.player_ucid = ANY(%(ucids)s::text[])
 ORDER BY a.created_at DESC
 LIMIT 1
"""

_SQUADRON_INBOX_SQL = """
SELECT a.id AS id, a.player_ucid AS ucid, p.name AS name, a.message AS message,
       a.status AS status, a.created_at AS created_at, a.decided_at AS decided_at,
       a.decision_note AS decision_note, a.decided_by_ucid AS decided_by
  FROM squadron_applications a
  LEFT JOIN players p ON p.ucid = a.player_ucid
 WHERE a.squadron_id = %(squadron_id)s
 ORDER BY (a.status = 'pending') DESC, a.created_at DESC
 LIMIT 200
"""

_SQUADRON_COMMAND_SQL = """
SELECT s.co_ucid AS co, s.xo_ucid AS xo, s.name AS name, s.locked AS locked, s.role AS role
  FROM squadrons s
 WHERE s.id = %(squadron_id)s
"""

_SQUADRON_COMMANDED_SQL = """
SELECT s.id AS id
  FROM squadrons s
 WHERE s.co_ucid = ANY(%(ucids)s::text[])
    OR s.xo_ucid = ANY(%(ucids)s::text[])
 ORDER BY s.name
"""

_SQUADRON_APPLY_SQL = """
INSERT INTO squadron_applications (squadron_id, player_ucid, message)
VALUES (%(squadron_id)s, %(ucid)s, %(message)s)
ON CONFLICT (squadron_id, player_ucid) WHERE status = 'pending' DO NOTHING
RETURNING id
"""

_SQUADRON_WITHDRAW_SQL = """
UPDATE squadron_applications
   SET status = 'withdrawn', decided_at = (NOW() AT TIME ZONE 'UTC')
 WHERE squadron_id = %(squadron_id)s
   AND player_ucid = ANY(%(ucids)s::text[])
   AND status = 'pending'
RETURNING id
"""

_SQUADRON_DECIDE_SQL = """
UPDATE squadron_applications
   SET status = CASE WHEN %(approve)s THEN 'approved' ELSE 'declined' END,
       decided_at = (NOW() AT TIME ZONE 'UTC'),
       decided_by_ucid = %(ucid)s,
       decision_note = %(note)s,
       decided_via = %(via)s
 WHERE id = %(application_id)s
   AND squadron_id = %(squadron_id)s
   AND status = 'pending'
RETURNING id, player_ucid AS ucid, status, decision_note
"""

_SQUADRON_JOIN_SQL = """
INSERT INTO squadron_members (squadron_id, player_ucid)
VALUES (%(squadron_id)s, %(ucid)s)
ON CONFLICT (squadron_id, player_ucid) DO NOTHING
"""


def _viewer_ucids(value: Any) -> list[str]:
    """The viewer's UCIDs as the array every statement binds — one entry per linked pilot."""
    return [str(entry) for entry in (value or ()) if str(entry or "").strip()]


async def squadron_application_mine(pool: Any, squadron_id: Any, ucids: Any) -> dict | None:
    """The viewer's newest application to *squadron_id*, whatever became of it, or ``None``.

    Newest first, one row: a pilot may have an older declined answer and a pending application now,
    and the live one is the one the page must show.
    """
    owners = _viewer_ucids(ucids)
    if not owners:
        return None
    async with pool.connection() as conn:
        if not await _table_exists(conn, "squadron_applications"):
            return None
        rows = await _fetch_all(conn, _SQUADRON_APPLICATION_MINE_SQL,
                                {"squadron_id": int(squadron_id), "ucids": owners})
    return rows[0] if rows else None


async def squadron_command(pool: Any, squadron_id: Any, ucids: Any) -> dict | None:
    """The squadron's command row plus the viewer's own rank in it: ``'CO'``, ``'XO'`` or ``None``.

    One question, one answer: the management page and every decision route ask this, so a viewer who
    is not a commander can never reach a decision by a second path.
    """
    async with pool.connection() as conn:
        if not await _table_exists(conn, "squadrons"):
            return None
        rows = await _fetch_all(conn, _SQUADRON_COMMAND_SQL, {"squadron_id": int(squadron_id)})
    if not rows:
        return None
    entry = dict(rows[0])
    owners = set(_viewer_ucids(ucids))
    entry["rank"] = ("CO" if str(entry.get("co") or "") in owners
                     else "XO" if str(entry.get("xo") or "") in owners
                     else None)
    return entry


async def squadron_application_inbox(pool: Any, squadron_id: Any) -> list[dict]:
    """Every application to one squadron: the pending ones first, then the decided history."""
    async with pool.connection() as conn:
        if not await _table_exists(conn, "squadron_applications"):
            return []
        rows = await _fetch_all(conn, _SQUADRON_INBOX_SQL, {"squadron_id": int(squadron_id)})
    return [dict(row) for row in rows]


async def squadrons_commanded(pool: Any, ucids: Any) -> list[int]:
    """The ids of the squadrons this viewer commands — the door to the management pages."""
    owners = _viewer_ucids(ucids)
    if not owners:
        return []
    async with pool.connection() as conn:
        if not await _table_exists(conn, "squadrons"):
            return []
        rows = await _fetch_all(conn, _SQUADRON_COMMANDED_SQL, {"ucids": owners})
    return [int(row.get("id") or 0) for row in rows if row.get("id")]


async def apply_to_squadron(pool: Any, squadron_id: Any, ucid: Any, message: str) -> int | None:
    """Record an application and answer its id, or ``None`` when one is already pending."""
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _SQUADRON_APPLY_SQL,
                                {"squadron_id": int(squadron_id), "ucid": str(ucid),
                                 "message": (message or "").strip() or None})
    return int(rows[0]["id"]) if rows else None


async def withdraw_application(pool: Any, squadron_id: Any, ucids: Any) -> bool:
    """Take back the viewer's pending application; ``False`` when there was none to take back."""
    owners = _viewer_ucids(ucids)
    if not owners:
        return False
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _SQUADRON_WITHDRAW_SQL,
                                {"squadron_id": int(squadron_id), "ucids": owners})
    return bool(rows)


async def decide_application(pool: Any, squadron_id: Any, application_id: Any, ucid: Any,
                             approve: bool, note: str, via: str = "site") -> dict | None:
    """Approve or decline one pending application, and put an approved pilot on the roster.

    ``None`` when the row is no longer pending — the caller must treat that as "somebody decided
    first", never as a failure — so two commanders clicking at once cannot approve twice or turn an
    approval back into a decline.
    """
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _SQUADRON_DECIDE_SQL,
                                {"application_id": int(application_id),
                                 "squadron_id": int(squadron_id), "ucid": str(ucid or "") or None,
                                 "approve": bool(approve), "note": (note or "").strip() or None,
                                 "via": via})
        if not rows:
            return None
        decided = dict(rows[0])
        if approve:
            # the join statement ends in ON CONFLICT DO NOTHING and answers no rows: psycopg raises
            # "the last operation didn't produce records" when a cursor is iterated over it, which
            # rolled the whole approval back. It is executed, not fetched.
            await conn.execute(_SQUADRON_JOIN_SQL,
                               {"squadron_id": int(squadron_id), "ucid": decided["ucid"]})
    return decided


_DISCORD_ID_SQL = """
SELECT p.discord_id AS discord_id
  FROM players p
 WHERE p.ucid = %(ucid)s
 LIMIT 1
"""


_PLAYER_NAME_SQL = """
SELECT p.name AS name
  FROM players p
 WHERE p.ucid = %(ucid)s
 LIMIT 1
"""


async def player_name(pool: Any, ucid: Any) -> str:
    """The pilot's recorded in-game name, or ``""`` when no ``players`` row carries the UCID.

    A name is a property of the PLAYER record and carries no server column, so this read has no
    site filter; the caller states the name of the pilot it already scoped. An unlinked or unknown
    UCID answers ``""`` — the caller's own fallback, never an exception.
    """
    if not ucid:
        return ""
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _PLAYER_NAME_SQL, {"ucid": str(ucid)})
    if not rows:
        return ""
    return str(rows[0].get("name") or "")


async def squadron_commanders_ucids(pool: Any, squadron_id: Any) -> list[str]:
    """The UCIDs of one squadron's CO and XO — the two pilots an application is offered to."""
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _SQUADRON_COMMAND_SQL, {"squadron_id": int(squadron_id)})
    if not rows:
        return []
    entry = dict(rows[0])
    return [str(entry[key]) for key in ("co", "xo") if str(entry.get(key) or "").strip()]


async def discord_id_for_ucid(pool: Any, ucid: Any) -> int | None:
    """The Discord account a pilot's record is linked to, or ``None`` when it has no link.

    A squadron message is addressed by pilot link, and a pilot who never linked Discord cannot be
    messaged at all: that is a skip, not an error, and the site's own page carries the answer.
    """
    if not ucid:
        return None
    async with pool.connection() as conn:
        rows = await _fetch_all(conn, _DISCORD_ID_SQL, {"ucid": str(ucid)})
    if not rows:
        return None
    try:
        return int(rows[0].get("discord_id"))
    except (TypeError, ValueError):
        return None
