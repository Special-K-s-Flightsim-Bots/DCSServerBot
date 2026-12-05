"""The Nodes table's Storage column: every fixed drive of every node, from a POLL CACHE.

The column states, per node, each fixed drive and the room left on it, tightest first. Those figures
belong to another MACHINE (``Node.disk_usage()``), so — exactly like the DCS version chip — they are
POLLED in the background (``services/webservice/storage.py``) and the render only reads the cache.

Pins: the node primitive lists only the drives a node's own files can live on, tightest first; the
poller caches a node's drives and a RAISING (or timing-out) node keeps NO entry, so no stale figure is
presented as current; an offline node renders a dash and sorts last; the cell lists drives tightest
first; the warn pill appears below a tenth free and not above it; the column sorts ascending-first and
its header link carries the sort parameter; and a render issues no node call.
"""
from __future__ import annotations

import collections
import re
import types

import pytest

from conftest import asgi_client, create_app, install_shell
from core.data.impl import nodeimpl
from services.webservice import readmodels, storage
from services.webservice.readmodels.model import DriveView, NodeView
from services.webservice.readmodels import views as view_layer
from test_webui_dashboard import BOT_YAML, _hash, _login

GIB = 1024 ** 3
MASTER = "dcs-master-01"
TIGHT = "dcs-tight-01"
LOOSE = "dcs-loose-01"
DEAD = "dcs-dead-01"


# ------------------------------------------------------------------------------ test doubles

class _Node:
    """A node double whose ``disk_usage()`` records every call and answers canned drives."""

    def __init__(self, name, drives=None, *, fail=False, delay=0.0, master=False):
        self.name = name
        self.master = master
        self.instances = {}
        self.all_nodes = None
        self.drives = list(drives or [])
        self.fail = fail
        self.delay = delay
        self.calls: list[str] = []

    async def disk_usage(self):
        self.calls.append("disk_usage")
        if self.delay:
            import asyncio
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("the node is unreachable")
        return [dict(drive) for drive in self.drives]


class _PoisonNode(_Node):
    """A node whose ``disk_usage()`` FAILS THE TEST if a render ever reaches it."""

    async def disk_usage(self):
        raise AssertionError("a page render issued node.disk_usage()")


def _drive(label, total, free):
    return {"drive": label, "total": total, "free": free}


def _bare_nodeimpl():
    """A ``NodeImpl`` with no constructor: ``disk_usage`` reads nothing off ``self``."""
    return nodeimpl.NodeImpl.__new__(nodeimpl.NodeImpl)


@pytest.fixture(autouse=True)
def _clean_storage():
    """The cache is PROCESS state: an entry (or a pass stamp) left by one test would answer another."""
    storage.reset()
    storage.POLLER.measured_at = None
    storage.POLLER.measured = ()
    yield
    storage.reset()
    storage.POLLER.measured_at = None
    storage.POLLER.measured = ()


# ---------------------------------------------------------------- 1. the node primitive itself

@pytest.mark.asyncio
async def test_disk_usage_lists_only_the_drives_a_nodes_files_can_live_on(monkeypatch):
    """Fixed drives only: removable, CD-ROM and remote mounts are left out, and so is a zero-size one.

    The method reads nothing off ``self``, so it is driven directly with ``None`` — the partition scan
    and the measurement are the two things it touches, and both are injected here.
    """
    parts = [
        collections.namedtuple("Part", "device mountpoint fstype opts")("C:\\", "C:\\", "NTFS",
                                                                        "rw,fixed"),
        collections.namedtuple("Part", "device mountpoint fstype opts")("D:\\", "D:\\", "NTFS",
                                                                        "rw,fixed"),
        collections.namedtuple("Part", "device mountpoint fstype opts")("E:\\", "E:\\", "FAT32",
                                                                        "rw,removable"),
        collections.namedtuple("Part", "device mountpoint fstype opts")("F:\\", "F:\\", "CDFS",
                                                                        "ro,cdrom"),
        collections.namedtuple("Part", "device mountpoint fstype opts")("\\\\host\\share",
                                                                        "\\\\host\\share",
                                                                        "NTFS", "rw,remote"),
        collections.namedtuple("Part", "device mountpoint fstype opts")("G:\\", "G:\\", "NTFS",
                                                                        "rw,fixed"),
    ]
    space = {"C:\\": (100 * GIB, 90 * GIB), "D:\\": (100 * GIB, 5 * GIB),
             "E:\\": (8 * GIB, 1 * GIB), "F:\\": (1 * GIB, 0), "G:\\": (0, 0)}
    monkeypatch.setattr(nodeimpl.psutil, "disk_partitions", lambda all=False: list(parts))
    monkeypatch.setattr(nodeimpl, "get_drive_space", lambda mount: space[mount])
    monkeypatch.setattr(nodeimpl, "_filesystem_id", lambda mount: mount.rstrip("\\"))

    drives = await nodeimpl.NodeImpl.disk_usage(_bare_nodeimpl())

    assert [drive["drive"] for drive in drives] == ["D:", "C:"], \
        "removable, CD-ROM, remote, zero-size and unmeasurable mounts are all left out"
    assert drives[0] == {"drive": "D:", "total": 100 * GIB, "free": 5 * GIB}
    assert drives[0]["free"] / drives[0]["total"] < drives[1]["free"] / drives[1]["total"], \
        "the tightest drive is the first entry"


@pytest.mark.asyncio
async def test_disk_usage_clamps_a_free_figure_above_the_drive_size(monkeypatch):
    """A nonsense answer from the platform is clamped, never carried into the column."""
    part = collections.namedtuple("Part", "device mountpoint fstype opts")("C:\\", "C:\\", "NTFS",
                                                                          "rw,fixed")
    monkeypatch.setattr(nodeimpl.psutil, "disk_partitions", lambda all=False: [part])
    monkeypatch.setattr(nodeimpl, "get_drive_space", lambda mount: (100 * GIB, 400 * GIB))
    drives = await nodeimpl.NodeImpl.disk_usage(_bare_nodeimpl())
    assert drives == [{"drive": "C:", "total": 100 * GIB, "free": 100 * GIB}]


@pytest.mark.asyncio
async def test_a_volume_mounted_twice_is_listed_once(monkeypatch):
    """One filesystem is one drive: a bind mount of the same volume is not a second line."""
    part = collections.namedtuple("Part", "device mountpoint fstype opts")
    parts = [part("C:\\", "C:\\", "NTFS", "rw,fixed"), part("C:\\", "C:\\bind", "NTFS", "rw,fixed")]
    monkeypatch.setattr(nodeimpl.psutil, "disk_partitions", lambda all=False: list(parts))
    monkeypatch.setattr(nodeimpl, "get_drive_space", lambda mount: (100 * GIB, 5 * GIB))
    monkeypatch.setattr(nodeimpl, "_filesystem_id", lambda mount: "same-volume")

    drives = await nodeimpl.NodeImpl.disk_usage(_bare_nodeimpl())
    assert len(drives) == 1, drives


# --------------------------------------------------------------------------- 1b. the remote proxy

@pytest.mark.asyncio
async def test_the_proxy_normalises_a_remote_nodes_answer():
    """A REMOTE answer is read as ``{"drive", "total", "free"}`` dicts and nothing else, so a caller
    sees one shape whether the node is local or remote."""
    from core.data.proxy.nodeproxy import NodeProxy

    class _Bus:
        def __init__(self, answer):
            self.answer = answer
            self.sent: list[dict] = []

        async def send_to_node_sync(self, message, node=None, timeout=None):
            self.sent.append(message)
            return self.answer

    proxy = object.__new__(NodeProxy)
    proxy.name = "remote-01"
    proxy.slow_system = False
    proxy.bus = _Bus([{"drive": "D:", "total": 100, "free": 40},
                      {"drive": "X:", "total": 0, "free": 0},
                      {"drive": "Y:"},
                      ["not", "a", "dict"]])

    drives = await proxy.disk_usage()

    assert drives == [{"drive": "D:", "total": 100, "free": 40}], \
        "a zero-size entry and an unreadable one are dropped, never half-read"
    assert proxy.bus.sent[0]["object"] == "Node" and proxy.bus.sent[0]["method"] == "disk_usage"


# ---------------------------------------------------------------------------- 2. the poll cache

@pytest.mark.asyncio
async def test_one_pass_caches_a_nodes_drives_tightest_first():
    cache = storage.StorageCache()
    poller = storage.StoragePoller(cache)
    node = _Node(TIGHT, [_drive("C:", 100 * GIB, 80 * GIB), _drive("E:", 100 * GIB, 5 * GIB)])

    assert await poller.tick({TIGHT: node}) == (TIGHT,)
    assert node.calls == ["disk_usage"], "one call per live node, nothing else"

    drives = cache.entry(TIGHT)
    assert [drive.drive for drive in drives] == ["E:", "C:"], "cached tightest first"
    assert drives[0].free == 5 * GIB and drives[0].total == 100 * GIB


@pytest.mark.asyncio
async def test_a_raising_node_keeps_no_entry_not_the_previous_answer():
    """The failure rule: NO stale figure and NO zero — the node's drives are simply not stated."""
    cache = storage.StorageCache()
    poller = storage.StoragePoller(cache)
    poller.cache.record(TIGHT, [_drive("E:", 100 * GIB, 5 * GIB)])

    assert await poller.tick({TIGHT: _Node(TIGHT, fail=True)}) == ()
    assert cache.entry(TIGHT) is None, "a failed pass must not leave the previous answer behind"


@pytest.mark.asyncio
async def test_a_timing_out_node_keeps_no_entry():
    cache = storage.StorageCache()
    poller = storage.StoragePoller(cache, timeout_seconds=0.01)
    cache.record(TIGHT, [_drive("E:", 100 * GIB, 5 * GIB)])

    assert await poller.tick({TIGHT: _Node(TIGHT, [_drive("E:", 1, 1)], delay=0.2)}) == ()
    assert cache.entry(TIGHT) is None


@pytest.mark.asyncio
async def test_an_offline_node_is_never_asked_and_its_entry_is_dropped():
    cache = storage.StorageCache()
    poller = storage.StoragePoller(cache)
    cache.record(DEAD, [_drive("E:", 100 * GIB, 5 * GIB)])

    assert await poller.tick({DEAD: None}) == ()
    assert cache.entry(DEAD) is None, "a node nobody measured keeps no figure"


@pytest.mark.asyncio
async def test_a_failed_pass_logs_once_per_transition(caplog):
    """One warning for the first failure of a node; quiet until a success clears the latch."""
    import logging

    cache = storage.StorageCache()
    poller = storage.StoragePoller(cache)
    with caplog.at_level(logging.WARNING, logger="services.webservice.storage"):
        await poller.tick({TIGHT: _Node(TIGHT, fail=True)})
        await poller.tick({TIGHT: _Node(TIGHT, fail=True)})
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1, "a node that is down must not log a warning a minute"

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="services.webservice.storage"):
        await poller.tick({TIGHT: _Node(TIGHT, [_drive("E:", 1, 1)], fail=True)})
    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


@pytest.mark.asyncio
async def test_a_pass_is_due_again_only_after_the_poll_interval():
    now = [0.0]
    poller = storage.StoragePoller(storage.StorageCache(), poll_seconds=60, clock=lambda: now[0])
    assert poller.claim() is True
    assert poller.claim() is False, "a pass in flight is not started twice"
    now[0] = 61
    assert poller.claim() is True


# ------------------------------------------------------------------------------ 3. the read model

def _source(entries, declared=None, servers=()):
    return readmodels.LiveSource(nodes=entries, servers=servers,
                                 declared_instances=declared or {}, node=entries.get(MASTER))


def test_the_row_reads_the_cache_and_a_live_node_carries_its_drives():
    node = _PoisonNode(MASTER, master=True)
    storage.record(MASTER, [_drive("E:", 100 * GIB, 5 * GIB)])
    view = {row.name: row for row in readmodels.nodes(_source({MASTER: node}))}[MASTER]
    assert [drive.drive for drive in view.storage] == ["E:"]
    assert view.storage[0].free_label == "5.0 GB", "the figure the cell prints"


def test_an_offline_node_carries_no_storage_even_with_a_cached_answer():
    storage.record(DEAD, [_drive("E:", 100 * GIB, 5 * GIB)])
    view = {row.name: row for row in readmodels.nodes(_source({DEAD: None}))}[DEAD]
    assert view.online is False
    assert view.storage is None, "nobody measured it since it went away"


def test_a_node_with_no_cache_entry_carries_no_storage():
    view = {row.name: row for row in readmodels.nodes(_source({MASTER: _Node(MASTER)}))}[MASTER]
    assert view.storage is None


def test_a_render_issues_no_node_call():
    """``_PoisonNode.disk_usage`` raises if a render reaches it; the whole overview is rendered."""
    poison = _PoisonNode(MASTER, master=True)
    source = _source({MASTER: poison, DEAD: None})
    for _ in range(3):
        readmodels.nodes(source)
        readmodels.overview(source)
    assert poison.calls == [], "a render must not ask a node for its drives"


# ------------------------------------------------------------------------------- 4. the sorting

def _row(name, drives, *, online=True, master=False):
    return NodeView(name=name, master=master, online=online, instances=1, servers=1,
                    players=0, storage=drives)


def _drives(*pairs):
    return tuple(DriveView(drive=label, total=total, free=free) for label, total, free in pairs)


def test_the_storage_column_is_a_numeric_column_that_leads_ascending():
    column = {column.key: column for column in view_layer.TABLE_COLUMNS["nodes"]}["storage"]
    assert column.label == "Storage"
    assert column.kind == view_layer.NUM, "the cell is a figure, so it aligns and compares as one"
    assert view_layer.natural_direction(column.kind, column.natural) == "asc", \
        "the tightest node is the interesting end, so a first click asks for ascending"


def test_the_column_sorts_the_tightest_node_first_and_the_row_with_no_entry_last():
    rows = [_row("a-loose", _drives(("D:", 200 * GIB, 100 * GIB))),
            _row("b-none", None, online=False),
            _row("c-tight", _drives(("E:", 100 * GIB, 5 * GIB), ("C:", 100 * GIB, 80 * GIB)))]
    ordered = view_layer.sort_rows("nodes", rows, "storage", "asc")
    assert [row.name for row in ordered] == ["c-tight", "a-loose", "b-none"]
    assert view_layer.sort_rows("nodes", rows, "storage", "desc")[-1].name == "c-tight"


def test_the_header_link_carries_the_sort_parameter():
    table = view_layer.table_view("/nodes", "nodes", [], sort="name", direction="asc")
    column = {view.key: view for view in table.columns}["storage"]
    assert "sort=storage" in column.link and "dir=asc" in column.link
    assert column.arrow == "↕" and column.aria_sort == "none"

    active = view_layer.table_view("/nodes", "nodes", [], sort="storage", direction="asc")
    column = {view.key: view for view in active.columns}["storage"]
    assert column.active is True and column.direction == "desc", "a second click reverses it"
    assert column.aria_sort == "ascending"


# ------------------------------------------------------------------------------ 5. the rendered cell

def _build(config_dir, users):
    app = create_app()
    install_shell(app, node=types.SimpleNamespace(master=True, config_dir=str(config_dir)),
                  config={"session": {"secret": "s" * 40, "cookie_name": "dcssb_ui",
                                      "max_age": 600},
                          "auth": {"public_base_url": "http://localhost:9876",
                                   "local": {"enabled": True, "users": users}}})
    return app


def _users():
    return [{"username": "specialk", "password_hash": _hash(), "roles": ["Admin"]}]


@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "bot.yaml").write_text(BOT_YAML, encoding="utf-8")
    return tmp_path


def _cells(html: str) -> dict:
    """The Nodes table's rows as ``{name: storage cell html}`` — what a reader sees, per row."""
    body = html.split("<tbody")[1].split("</tbody>")[0] if "<tbody" in html else ""
    cells: dict = {}
    for tr in body.split("<tr>")[1:]:
        name = re.search(r"<b>(.*?)</b>", tr)
        storage_cell = re.search(r'<td class="num sto">(.*?)</td>', tr)
        if name and storage_cell:
            cells[name.group(1)] = storage_cell.group(1)
    return cells


async def _render(config_dir, source, path="/nodes"):
    app = _build(config_dir, _users())
    app.state.webui_source_provider = lambda: source
    async with asgi_client(app) as client:
        await _login(client, "specialk")
        return (await client.get(path)).text


@pytest.mark.asyncio
async def test_the_cell_lists_every_drive_tightest_first_from_the_cache(config_dir):
    tight = _PoisonNode(TIGHT)
    loose = _PoisonNode(LOOSE)
    storage.record(TIGHT, [_drive("C:", 100 * GIB, 80 * GIB), _drive("E:", 100 * GIB, 5 * GIB)])
    storage.record(LOOSE, [_drive("D:", 200 * GIB, 100 * GIB)])
    source = _source({TIGHT: tight, LOOSE: loose, DEAD: None})

    html = await _render(config_dir, source)
    cells = _cells(html)

    assert cells[TIGHT].index("E:") < cells[TIGHT].index("C:"), "the tightest drive is the first line"
    assert "5.0 GB" in cells[TIGHT] and "80.0 GB" in cells[TIGHT]
    assert "100 GB" in cells[LOOSE], "a whole hundred prints without a decimal"
    assert cells[DEAD].strip() == "—", "an offline node states a dash, never a zero"
    assert tight.calls == [] and loose.calls == [], "the render read the cache, never the nodes"


@pytest.mark.asyncio
async def test_the_warn_pill_appears_below_a_tenth_free_and_not_above_it(config_dir):
    storage.record(TIGHT, [_drive("E:", 100 * GIB, 5 * GIB)])
    storage.record(LOOSE, [_drive("D:", 200 * GIB, 100 * GIB)])
    source = _source({TIGHT: _PoisonNode(TIGHT), LOOSE: _PoisonNode(LOOSE)})

    cells = _cells(await _render(config_dir, source))

    assert '<span class="tag a"><span class="mono">E:</span> 5.0 GB</span>' in cells[TIGHT], \
        "a drive under a tenth free wears the existing warn pill"
    assert 'class="tag a"' not in cells[LOOSE], "half free is not a warning"


@pytest.mark.asyncio
async def test_the_column_renders_in_the_header_with_its_sort_link(config_dir):
    storage.record(TIGHT, [_drive("E:", 100 * GIB, 5 * GIB)])
    source = _source({TIGHT: _PoisonNode(TIGHT)})

    html = await _render(config_dir, source, "/nodes?sort=storage&dir=asc")

    header = html.split("<thead")[1].split("</thead>")[0]
    assert "Storage" in header
    assert "sort=storage" in header, "the header cell links to the column's own order"
    cells = _cells(html)
    assert "5.0 GB" in cells[TIGHT], "the sorted render still states the figure"


@pytest.mark.asyncio
async def test_the_dashboard_nodes_tab_renders_the_same_cell(config_dir):
    """The dashboard's Nodes tab and /nodes draw ONE table component, so the column is in both."""
    storage.record(TIGHT, [_drive("E:", 100 * GIB, 5 * GIB)])
    source = _source({TIGHT: _PoisonNode(TIGHT)})

    cells = _cells(await _render(config_dir, source, "/?tab=nodes"))

    assert '<span class="mono">E:</span> 5.0 GB' in cells[TIGHT]


# ------------------------------------------------------------------------------- 6. the catalogs

def test_every_catalog_carries_the_storage_label():
    """"Storage" is a new msgid, so every shipped catalog must state it (an empty msgstr is honest)."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "locale"
    catalogs = sorted(root.glob("*/LC_MESSAGES/webui.po"))
    assert len(catalogs) == 9, catalogs
    for catalog in catalogs:
        text = catalog.read_text(encoding="utf-8")
        assert re.search(r'^msgid "Storage"\nmsgstr "[^"]+"', text, re.M), \
            f"{catalog.parent.parent.name} does not translate the Storage label"


def test_the_compiled_catalog_serves_the_translation():
    """The runtime reads the ``.mo``: a fresh ``.po`` nobody compiled would still say "Storage"."""
    import gettext
    from pathlib import Path

    mo = Path(__file__).resolve().parent.parent / "locale" / "de" / "LC_MESSAGES" / "webui.mo"
    with mo.open("rb") as handle:
        translation = gettext.GNUTranslations(handle)
    assert translation.gettext("Storage") != "Storage"
