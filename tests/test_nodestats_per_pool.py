"""Every database pool a node runs is its own ``nodestats`` row and its own row on the Load panel.

WHAT THIS SUITE PINS
--------------------
1. WRITER — a node holding a sync, an async and a cluster pool writes three rows, each carrying
   that pool's own name and figures; a node without a cluster pool writes two (control). A pool the
   node does not hold is absent, never a zero row.
2. MIGRATION AGREEMENT — ``tables.sql``'s ``nodestats`` is exactly the shape the hop produces, the
   hop is ``ADD COLUMN IF NOT EXISTS`` (running it twice is safe), the column has a default so a
   pre-hop row reads as one pool, and the hop file is named after the installed version the version
   bump triggers.
3. READ/RENDER — four pool rows reach the Pools graph's hover readout as four named rows, each
   carrying free · queued · wait; a single pool is one row and no empty row (control).
4. AGGREGATE CONTROL — the ``/node statistics`` figure still reads one sample per minute from the
   rows: ``pool_available`` is the MINIMUM across the minute's pools (the worst pool). This is green
   before and after the change and is not the new per-pool behaviour.
5. RESILIENCE — one pool whose own stats read raises costs its own row and nothing else: the other
   pools still write this minute, and the failure is logged as a WARNING naming that pool. The
   webservice module being absent and the webservice's ``pool()`` raising are two different silences:
   the first is an import failure that yields no row, the second is logged at DEBUG and yields no row.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from plugins.monitoring import stats_read
from services.monitoring import service as monitoring
from services.monitoring.service import MonitoringService
from services.webservice.pages import dashboard as page
from test_webui_load_tab import app, fetch, payload, series, stub_read

REPO = Path(__file__).resolve().parent.parent
TABLES = REPO / "plugins" / "admin" / "db" / "tables.sql"
PREVIOUS_HOP = REPO / "plugins" / "admin" / "db" / "update_v3.2.sql"
HOP = REPO / "plugins" / "admin" / "db" / "update_v3.3.sql"
VERSION_FILE = REPO / "plugins" / "admin" / "version.py"


# ══════════════════════════════════════════════════════════════ the writer's doubles


class _Conn:
    """A connection recording every INSERT it is handed."""

    def __init__(self, writes: list[tuple[str, tuple]]):
        self.writes = writes

    async def execute(self, statement: str, params: tuple):
        self.writes.append((statement, params))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Pool:
    """A pool double: its own name, its own figures, and the calls it received."""

    def __init__(self, name: str, **stats):
        self.name = name
        self._stats = dict(stats)
        self.popped = 0

    def get_stats(self):
        return dict(self._stats)

    def pop_stats(self):
        self.popped += 1
        return dict(self._stats)


class AsyncPool(Pool):
    """The pool the writer also reads a connection from."""

    def __init__(self, name: str, **stats):
        super().__init__(name, **stats)
        self.writes: list[tuple[str, tuple]] = []

    def connection(self):
        return _Conn(self.writes)


class SickPool(Pool):
    """A pool whose own stats read fails."""

    def get_stats(self):
        raise RuntimeError("stats unavailable")


def service(node_pools: dict, monkeypatch) -> MonitoringService:
    """A ``MonitoringService`` over the given pool doubles, with the bus faked."""
    instance = object.__new__(MonitoringService)
    instance.node = types.SimpleNamespace(name="Node-1", **node_pools)
    instance.pool = node_pools.get("pool")
    instance.apool = node_pools["apool"]
    instance.log = logging.getLogger("test-nodestats")
    bus = types.SimpleNamespace(loop=asyncio.get_running_loop(),
                                udp_server=types.SimpleNamespace(message_queue={}))
    instance.bus = bus
    monkeypatch.setattr(monitoring.ServiceRegistry, "get", classmethod(lambda cls, t: bus))
    return instance


def no_webservice(monkeypatch):
    """The webservice pool is absent in a process that does not run it."""
    from services.webservice import db_pool
    monkeypatch.setattr(db_pool, "pool", lambda: None)


# ══════════════════════════════════════════════════════════════ 1. the writer


@pytest.mark.asyncio
async def test_a_node_with_three_pools_writes_three_rows(monkeypatch):
    """Each pool names itself and carries its own numbers — no pool overwrites another."""
    no_webservice(monkeypatch)
    sync = Pool("SyncPool", pool_available=7, requests_queued=1, requests_wait_ms=12)
    apool = AsyncPool("AsyncPool", pool_available=3, requests_queued=0, requests_wait_ms=0)
    cluster = Pool("ClusterPool", pool_available=5, requests_queued=2, requests_wait_ms=9)
    svc = service({"pool": sync, "apool": apool, "cpool": cluster}, monkeypatch)

    await svc.nodestats()

    assert len(apool.writes) == 3, apool.writes
    written = {params[1]: params for _, params in apool.writes}
    assert list(written) == ["SyncPool", "AsyncPool", "ClusterPool"], written
    for name, pool in (("SyncPool", sync), ("AsyncPool", apool), ("ClusterPool", cluster)):
        params = written[name]
        assert params[0] == "Node-1", params
        assert params[2] == pool._stats["pool_available"], (name, params)
        assert params[3] == pool._stats["requests_queued"], (name, params)
        assert params[4] == pool._stats["requests_wait_ms"], (name, params)
    # every pool had its counters reset exactly once
    assert (sync.popped, apool.popped, cluster.popped) == (1, 1, 1)


@pytest.mark.asyncio
async def test_a_node_without_a_cluster_pool_writes_two_rows(monkeypatch):
    """CONTROL: a single-database install has no cluster pool, so no fabricated cluster row."""
    no_webservice(monkeypatch)
    svc = service({"pool": Pool("SyncPool", pool_available=7),
                   "apool": AsyncPool("AsyncPool", pool_available=3)}, monkeypatch)

    await svc.nodestats()

    names = [params[1] for _, params in svc.apool.writes]
    assert names == ["SyncPool", "AsyncPool"], names


@pytest.mark.asyncio
async def test_the_webservice_pool_is_written_when_the_process_runs_it(monkeypatch):
    """The webservice's own pool is a row too, named as its module names it."""
    from services.webservice import db_pool
    web = Pool(db_pool.POOL_NAME, pool_available=6, requests_queued=0, requests_wait_ms=0)
    monkeypatch.setattr(db_pool, "pool", lambda: web)
    svc = service({"pool": Pool("SyncPool", pool_available=7),
                   "apool": AsyncPool("AsyncPool", pool_available=3)}, monkeypatch)

    await svc.nodestats()

    names = [params[1] for _, params in svc.apool.writes]
    assert names == ["SyncPool", "AsyncPool", "WebServicePool"], names


@pytest.mark.asyncio
async def test_one_sick_pool_costs_only_its_own_row(monkeypatch, caplog):
    """A pool whose own stats read raises loses its row; the other pools still write this minute.

    The healthy run first is the CONTROL: the same three pools write three rows of the same
    seven-column shape, so this test cannot pass by writing fewer rows for everybody.
    """
    no_webservice(monkeypatch)
    control_apool = AsyncPool("AsyncPool", pool_available=3)
    healthy = service({"pool": Pool("SyncPool", pool_available=7),
                       "apool": control_apool,
                       "cpool": Pool("ClusterPool", pool_available=5)}, monkeypatch)
    await healthy.nodestats()
    control = [params for _, params in control_apool.writes]
    assert [params[1] for params in control] == ["SyncPool", "AsyncPool", "ClusterPool"], control
    assert all(len(params) == 7 for params in control), control

    sick = SickPool("SyncPool")
    apool = AsyncPool("AsyncPool", pool_available=3)
    cluster = Pool("ClusterPool", pool_available=5)
    svc = service({"pool": sick, "apool": apool, "cpool": cluster}, monkeypatch)
    caplog.set_level(logging.WARNING, logger="test-nodestats")

    await svc.nodestats()

    names = [params[1] for _, params in apool.writes]
    assert names == ["AsyncPool", "ClusterPool"], names
    # the sick pool's counters are left for a minute that could read them
    assert (sick.popped, cluster.popped) == (0, 1), (sick.popped, cluster.popped)
    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING]
    assert any("SyncPool" in line and "stats unavailable" in line for line in warnings), warnings


@pytest.mark.asyncio
async def test_an_absent_webservice_module_writes_no_webservice_row(monkeypatch):
    """No webservice module in this process is an absent pool: no row, and no log line about it."""
    monkeypatch.setitem(sys.modules, "services.webservice", None)
    apool = AsyncPool("AsyncPool", pool_available=3)
    svc = service({"pool": Pool("SyncPool", pool_available=7), "apool": apool}, monkeypatch)

    await svc.nodestats()

    names = [params[1] for _, params in apool.writes]
    assert names == ["SyncPool", "AsyncPool"], names


@pytest.mark.asyncio
async def test_a_raising_webservice_pool_logs_debug_and_writes_no_row(monkeypatch, caplog):
    """A webservice that raises is not an absent one: the fault is logged at DEBUG, the row is not."""
    from services.webservice import db_pool

    def broken():
        raise RuntimeError("webservice pool is broken")

    monkeypatch.setattr(db_pool, "pool", broken)
    apool = AsyncPool("AsyncPool", pool_available=3)
    svc = service({"pool": Pool("SyncPool", pool_available=7), "apool": apool}, monkeypatch)
    caplog.set_level(logging.DEBUG, logger="test-nodestats")

    await svc.nodestats()

    names = [params[1] for _, params in apool.writes]
    assert names == ["SyncPool", "AsyncPool"], names
    debug = [record.getMessage() for record in caplog.records
             if record.levelno == logging.DEBUG]
    assert any("webservice pool is broken" in line for line in debug), debug


# ══════════════════════════════════════════════════════════════ 2. migration agreement


def _columns(sql: str) -> list[str]:
    """The column names of *sql*'s ``CREATE TABLE`` statement, in declaration order."""
    statement = next(part for part in sql.split(";") if "CREATE TABLE" in part.upper())
    body = statement[statement.index("(") + 1:statement.rindex(")")]
    names = []
    for line in body.split(","):
        token = line.strip().split()[0]
        if token and token.upper() not in ("PRIMARY", "UNIQUE", "CONSTRAINT"):
            names.append(token)
    return names


def test_the_code_version_is_the_bumped_one():
    """The pool hop stays the 3.3 -> 3.4 revision; the declared version is the one above it."""
    assert '__version__ = "3.5"' in VERSION_FILE.read_text(encoding="utf-8")
    assert HOP.exists(), f"missing hop {HOP.name}"
    assert HOP.name == "update_v3.3.sql", HOP.name


def test_tables_sql_is_the_shape_the_hop_produces():
    """Fresh install and migrated install must end up with the SAME nodestats columns.

    A migration file's text is the only observable: there is no behaviour to drive without a
    database, and the file is exactly what an install runs.
    """
    fresh = _columns(TABLES.read_text(encoding="utf-8"))
    before = _columns(PREVIOUS_HOP.read_text(encoding="utf-8"))
    hop = HOP.read_text(encoding="utf-8")

    assert "pool" in fresh, fresh
    assert "pool" not in before, before
    # the hop adds exactly the one column that is missing
    added = re.search(r"ADD COLUMN IF NOT EXISTS (\w+)", hop)
    assert added and added.group(1) == "pool", hop
    assert before + ["pool"] == fresh or sorted(before + ["pool"]) == sorted(fresh), (before, fresh)
    assert fresh == before[:2] + ["pool"] + before[2:], (before, fresh)


def test_the_hop_is_idempotent_and_defaults_a_pre_hop_row_to_one_pool():
    """Running the hop twice is safe, and an old row reads as the async pool, never NULL.

    A migration file's text is the only observable here for the same reason as the test above.
    """
    hop = HOP.read_text(encoding="utf-8")
    assert "IF NOT EXISTS" in hop, hop
    assert "NOT NULL" in hop, hop
    assert "DEFAULT 'AsyncPool'" in hop, hop
    fresh = TABLES.read_text(encoding="utf-8")
    assert "pool TEXT NOT NULL DEFAULT 'AsyncPool'" in fresh, fresh


# ══════════════════════════════════════════════════════════════ 3. read / render


def pool_entry(time, pool: str, available, *, queued=0, wait=0, node="dcs-master-01",
               asyncio_queue=2, dcs_queue=1) -> dict:
    return {"time": time, "node": node, "pool": pool, "pool_available": available,
            "requests_queued": queued, "requests_wait_ms": wait,
            "dcs_queue": dcs_queue, "asyncio_queue": asyncio_queue}


# name -> (available, queued, wait) in the Pools readout's palette order
FOUR_POOLS = {
    "SyncPool": (7, 1, 12),
    "AsyncPool": (3, 0, 0),
    "ClusterPool": (5, 2, 9),
    "WebServicePool": (6, 4, 100),
}


def cluster_scope() -> dict:
    return {"token": "", "kind": "cluster", "node": None, "server": None}


def four_pool_rows(rows: list[dict]) -> list[dict]:
    """One entry per pool per bucket, in a scrambled order so ordering is proved, not assumed."""
    return [pool_entry(row["time"], name, available, queued=queued, wait=wait)
            for row in rows
            for name, (available, queued, wait) in FOUR_POOLS.items()]


def test_four_pool_rows_become_four_panel_rows():
    """Four pools produce four named readout rows, each carrying free · queued · wait."""
    rows = series((1,))
    view = page.load_view(payload(rows, pool_rows=four_pool_rows(rows)), scale="24h",
                          scope=cluster_scope(), groups=[], masters=set(),
                          graph=page.POOL_GRAPH)

    assert view["pool"]["names"] == ["AsyncPool", "SyncPool", "ClusterPool", "WebServicePool"]
    assert view["pool"]["head"] == page.TIP_HEAD
    hover = view["chart"]["hover"]["rows"]
    assert len(hover) == 1, hover
    p = hover[0]["p"]
    assert len(p) == 4, p
    assert p == [["3", "0", "0 ms"], ["7", "1", "12 ms"],
                 ["5", "2", "9 ms"], ["6", "4", "100 ms"]], p


def test_one_pool_row_is_one_row_and_no_empty_row():
    """CONTROL: a node with a single pool is a single readout row, never a blank second one."""
    rows = series((1,))
    entry = pool_entry(rows[0]["time"], "AsyncPool", 3)
    view = page.load_view(payload(rows, pool_rows=[entry]), scale="24h",
                          scope=cluster_scope(), groups=[], masters=set(),
                          graph=page.POOL_GRAPH)

    assert view["pool"]["names"] == ["AsyncPool"]
    p = view["chart"]["hover"]["rows"][0]["p"]
    assert len(p) == 1, p
    assert p[0] == ["3", "0", "0 ms"], p


# ══════════════════════════════════════════════════════════════ 3b. the real panel


def pool_readout(body: str) -> str:
    """The rendered Pools readout block: one row per pool plus its header and queue line."""
    start = body.index('class="ld-tip ld-tip-pool"')
    return body[start:body.index("</div>", start)]


@pytest.mark.asyncio
async def test_the_panel_renders_four_pool_rows_and_names_each_pool(app, monkeypatch):
    """End to end through the page: four pools draw four named rows in the Pools readout."""
    page.reset_load_cache()
    rows = series((1, 2, 3))
    stub_read(monkeypatch, payload(rows, pool_rows=four_pool_rows(rows)))
    body = (await fetch(
        app, f"/?tab={page.LOAD_TAB}&{page.LOAD_GRAPH_PARAM}={page.POOL_GRAPH}")).text

    tip = pool_readout(body)
    names = re.findall(r'class="ld-tip-r" data-p="([^"]+)"', tip)
    assert names == ["AsyncPool", "SyncPool", "ClusterPool", "WebServicePool"], tip
    assert tip.count('class="ld-tip-r"') == 4, tip
    for name in names:
        assert (f'<span class="ld-tip-r" data-p="{name}"><b>{name}</b>'
                f'<em></em><em></em><em></em></span>') in tip, name
    assert 'role="table"' not in body, "the removed Nodes card table is back"


@pytest.mark.asyncio
async def test_the_panel_renders_one_pool_as_one_row(app, monkeypatch):
    """CONTROL: a single pool is one readout row, no empty follow-up row."""
    page.reset_load_cache()
    rows = series((1, 2, 3))
    per_pool = [pool_entry(row["time"], "AsyncPool", 3) for row in rows]
    stub_read(monkeypatch, payload(rows, pool_rows=per_pool))
    body = (await fetch(
        app, f"/?tab={page.LOAD_TAB}&{page.LOAD_GRAPH_PARAM}={page.POOL_GRAPH}")).text

    tip = pool_readout(body)
    assert tip.count('class="ld-tip-r"') == 1, tip
    assert re.findall(r'class="ld-tip-r" data-p="([^"]+)"', tip) == ["AsyncPool"]
    assert ('<span class="ld-tip-r" data-p="AsyncPool"><b>AsyncPool</b>'
            '<em></em><em></em><em></em></span>') in tip
    assert "SyncPool" not in tip


# ══════════════════════════════════════════════════════════════ 4. aggregate control


class RecordingPool:
    """A pool double that records the statement and params it was asked to run."""

    def __init__(self, rows=None):
        self.rows = rows or []
        self.statements: list[tuple[str, dict]] = []

    def connection(self):
        outer = self

        class Conn:
            def cursor(self, *a, **k):
                return Cursor(outer)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return Conn()


class Cursor:
    def __init__(self, pool: RecordingPool):
        self.pool = pool

    async def execute(self, statement, params):
        self.pool.statements.append((statement, params))

    def __aiter__(self):
        async def rows():
            for row in self.pool.rows:
                yield row
        return rows()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_the_figure_is_one_sample_per_minute_and_the_worst_pool():
    """The old figure still has one row per minute: pool availability is the MIN over the pools."""
    pool = RecordingPool()
    await stats_read.node_stats(pool, node="Node-1", period="hour")

    statement, params = pool.statements[-1]
    assert "MIN(pool_available)" in statement, statement
    assert "GROUP BY 1" in statement, statement
    assert "AND pool =" not in statement, statement
    assert params["node"] == "Node-1" and params["period"] == "hour", params


@pytest.mark.asyncio
async def test_the_read_can_also_name_one_pool():
    """The same read restricted to one pool keeps that pool's rows — the per-pool path exists."""
    pool = RecordingPool()
    await stats_read.node_stats(pool, node="Node-1", period="hour", pool_name="ClusterPool")

    statement, params = pool.statements[-1]
    assert "AND pool = %(pool)s" in statement, statement
    assert params["pool"] == "ClusterPool", params


@pytest.mark.asyncio
async def test_the_load_read_groups_by_node_and_pool():
    """The console's node read is per (node, pool), and a node with no rows still has one entry.

    The statement the function emits is the only observable here: the double holds no database, so
    the grouping is asserted on the query ``load_series`` builds, not on rows it returns.
    """
    pool = RecordingPool()
    await stats_read.load_series(pool, node=None)

    statement = pool.statements[1][0]  # series, nodes, sparks — the roster is the second
    assert "SELECT DISTINCT node FROM nodestats" in statement, statement
    assert "GROUP BY node, pool" in statement, statement
    assert "LEFT JOIN win w ON w.node = r.node" in statement, statement
    assert "AND node = %(node)s" not in statement, statement

    scoped = RecordingPool()
    await stats_read.load_series(scoped, node="Node-1")
    statement, params = scoped.statements[1]
    assert "AND node = %(node)s" in statement, statement
    assert params["node"] == "Node-1", params


# ══════════════════════════════════════════════════════════════ 4b. the per-pool read

@pytest.mark.asyncio
async def test_the_per_pool_read_keeps_the_pool_column_and_the_minute_grid():
    """The companion read returns one row per (minute, pool) with the ``pool`` column intact."""
    pool = RecordingPool()
    await stats_read.node_stats_by_pool(pool, node="Node-1", period="hour")

    statement, params = pool.statements[-1]
    assert "pool" in statement, statement
    assert "GROUP BY 1, 2" in statement, statement
    # the per-pool read must NOT reduce the window to the cross-pool MINIMUM
    assert "MIN(pool_available)" not in statement, statement
    assert "AND node = %(node)s" in statement, statement
    assert params["node"] == "Node-1" and params["period"] == "hour", params


# ══════════════════════════════════════════════════════════════ 5. the pool panel

from test_admin_nodestats_report import graph_for, env  # noqa: E402


@pytest.fixture()
def pool_element(monkeypatch):
    """The real element with both reads faked, keeping the figure's axes for the assertions."""
    import plugins.admin.reports as report_module

    answers: dict[str, list[dict]] = {'rows': [], 'pools': []}

    async def fake_node_stats(pool, *, node, period):
        return answers['rows']

    async def fake_by_pool(pool, *, node, period):
        return answers['pools']

    class Recorded(report_module.NodeStats):
        figure_axes: list = []

        async def render(self, node: str, period: str, **kwargs):
            await super().render(node=node, period=period)
            figure = self.env.figure
            assert figure is not None, "the figure was closed before it could be inspected"
            type(self).figure_axes = list(figure.axes)

    monkeypatch.setattr(report_module, 'NodeStats', Recorded)
    monkeypatch.setattr(report_module.stats_read, 'node_stats', fake_node_stats)
    monkeypatch.setattr(report_module.stats_read, 'node_stats_by_pool', fake_by_pool, raising=False)
    return Recorded, answers


def series_row(moment, pool_name: str, available: int) -> dict:
    return {'time': moment, 'pool': pool_name, 'pool_available': available,
            'requests_queued': 0, 'requests_wait_ms': 0, 'dcs_queue': 1, 'asyncio_queue': 2}


def pool_series_rows(spec: dict[str, int], count: int = 10) -> tuple[list[dict], list[dict]]:
    """The node-wide read (worst pool per minute) and the per-pool rows, one pool per key."""
    moments = [datetime(2026, 12, 9, 8, 0) + timedelta(minutes=index) for index in range(count)]
    node_wide = [{'time': moment, 'pool_available': min(spec.values()),
                  'requests_queued': 0, 'requests_wait_ms': 0, 'dcs_queue': 1,
                  'asyncio_queue': 2} for moment in moments]
    per_pool = [series_row(moment, name, value)
                for name, value in spec.items() for moment in moments]
    return node_wide, per_pool


@pytest.mark.asyncio
async def test_two_pools_draw_two_lines_each_in_its_own_colour(pool_element):
    """SyncPool at zero must not look like a busy AsyncPool: one line per pool, own colour."""
    NodeStats, answers = pool_element
    answers['rows'], answers['pools'] = pool_series_rows({'SyncPool': 0, 'AsyncPool': 8})
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    assert len(pool_ax.lines) == 2, f"the pool panel draws {len(pool_ax.lines)} lines for two pools"
    colours = [line.get_color() for line in pool_ax.lines]
    # AsyncPool, SyncPool (stable order), in the colourblind-safe Okabe-Ito palette
    assert colours == ['#0072B2', '#E69F00'], colours
    legend = pool_ax.get_legend()
    assert legend is not None, "the pool panel carries no legend"
    labels = [text.get_text() for text in legend.get_texts()]
    assert labels == ['AsyncPool', 'SyncPool'], labels


@pytest.mark.asyncio
async def test_one_pool_draws_one_line_and_one_legend_entry(pool_element):
    """CONTROL: a single pool is a single line and a single legend entry."""
    NodeStats, answers = pool_element
    answers['rows'], answers['pools'] = pool_series_rows({'AsyncPool': 8})
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    assert len(pool_ax.lines) == 1, pool_ax.lines
    assert pool_ax.lines[0].get_color() == '#0072B2'
    legend = pool_ax.get_legend()
    assert legend is not None
    assert [text.get_text() for text in legend.get_texts()] == ['AsyncPool']


@pytest.mark.asyncio
async def test_the_legend_is_legible_and_leaves_room_above_the_lines(pool_element):
    """The legend is pinned, not eyeballed: no frame, tick-sized text, and headroom above the lines."""
    NodeStats, answers = pool_element
    answers['rows'], answers['pools'] = pool_series_rows({'SyncPool': 0, 'AsyncPool': 8})
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    legend = pool_ax.get_legend()
    assert legend is not None
    assert legend.get_frame_on() is False, "the legend carries a frame"
    for text in legend.get_texts():
        assert text.get_fontsize() >= NodeStats.TICK_SIZE, text.get_fontsize()

    peak = max(np.nanmax(np.asarray(line.get_ydata(), dtype=float))
               for line in pool_ax.lines)
    bottom, top = pool_ax.get_ylim()
    assert bottom == pytest.approx(0), bottom
    assert top >= peak * 1.10, f"only {top} above a peak of {peak}"

    # two pools sit in one legend row, so at most two columns there
    assert legend._ncols <= 2, legend._ncols


@pytest.mark.asyncio
async def test_a_pool_outside_the_palette_is_still_drawn(pool_element):
    """A future pool is never dropped: an unknown name cycles the module's fixed colour list."""
    NodeStats, answers = pool_element
    answers['rows'], answers['pools'] = pool_series_rows({'FuturePool': 4})
    await graph_for(env()).render()

    pool_ax = NodeStats.figure_axes[0]
    assert len(pool_ax.lines) == 1, pool_ax.lines
    assert pool_ax.lines[0].get_color() in NodeStats.POOL_CYCLE
    legend = pool_ax.get_legend()
    assert [text.get_text() for text in legend.get_texts()] == ['FuturePool']
