"""Node-traffic change gate: an update cycle polls file metadata with one node.list_files()
call and only pulls, parses and publishes when the source signature changed or a trigger
forces a refresh."""
import asyncio
import fnmatch
import os
import posixpath

import pytest

from foothold_report_helpers import FIXTURES, UCID, UploadStatus, commands, embed_dump, make_plugin

BASE = "/saves"
SAVE = posixpath.join(BASE, "foothold_x.lua")
SAVE_B = posixpath.join(BASE, "foothold_b.lua")
BACKUP = SAVE + ".staged-backup"
RANKS = posixpath.join(BASE, "Foothold_Ranks.lua")
STATUS = posixpath.join(BASE, "foothold.status")
WAYPOINTS = posixpath.join(BASE, ".fhc", "fhc_waypoints.lua")


def _fixture(name):
    with open(os.path.join(FIXTURES, name), "rb") as f:
        return f.read()


SAVE_BYTES = _fixture("foothold_new.lua")
RANKS_BYTES = _fixture("ranks_new.lua")
STATUS_BYTES = b"C:\\Games\\DCS\\Missions\\Saves\\foothold_x.lua"


class _BaseNode:
    """In-memory node: a mutable file table with explicit (size, mtime) metadata, every
    read_file/list_directory/write recorded."""

    def __init__(self, files=None):
        self.files = {}
        self.meta = {}
        self.reads = []
        self.list_calls = []
        self.removed = []
        self.fail_read = set()
        self.folders = set()
        self._mtime = 1_000.0
        for path, data in (files or {}).items():
            self.put(path, data)

    def _next(self):
        self._mtime += 1.0
        return self._mtime

    def put(self, path, data, *, mtime=None, size=None):
        path = path.replace("\\", "/")
        self.files[path] = data
        self.meta[path] = (len(data) if size is None else size,
                           mtime if mtime is not None else self._next())

    def touch(self, path, mtime=None):
        path = path.replace("\\", "/")
        size, _ = self.meta[path]
        self.meta[path] = (size, mtime if mtime is not None else self._next())

    def remove(self, path):
        path = path.replace("\\", "/")
        self.files.pop(path, None)
        self.meta.pop(path, None)

    async def read_file(self, path):
        path = path.replace("\\", "/")
        self.reads.append(path)
        if path in self.fail_read:
            raise RuntimeError(f"read failed: {path}")
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    async def write_file(self, target, source, overwrite=False):
        target = target.replace("\\", "/")
        with open(source, "rb") as f:
            self.put(target, f.read())
        return UploadStatus.OK

    async def list_directory(self, path, *, pattern="*", order=None, is_dir=False, ignore=None,
                             traverse=False):
        base = path.replace("\\", "/").rstrip("/") or "/"
        pats = [pattern] if isinstance(pattern, str) else list(pattern)
        if is_dir:
            dirs = {posixpath.dirname(p) for p in self.files} | self.folders
            found = [d for d in dirs if d != base and posixpath.dirname(d) == base
                     and any(fnmatch.fnmatch(posixpath.basename(d), pat) for pat in pats)]
            return base, sorted(found)
        found = [p for p in self.meta if posixpath.dirname(p) == base
                 and any(fnmatch.fnmatch(posixpath.basename(p), pat) for pat in pats)]
        found.sort(key=lambda p: self.meta[p][1], reverse=True)
        return base, found

    async def create_directory(self, path):
        self.folders.add(path.replace("\\", "/").rstrip("/"))

    async def remove_file(self, path):
        path = path.replace("\\", "/")
        self.removed.append(path)
        for f in [f for f in self.files if fnmatch.fnmatch(f, path)]:
            self.remove(f)


class MemoryNode(_BaseNode):
    fail_list = False

    async def list_files(self, path, *, pattern="*"):
        path = path.replace("\\", "/")
        self.list_calls.append((path, tuple(pattern) if isinstance(pattern, list) else pattern))
        if self.fail_list:
            raise TimeoutError("list_files is not supported")
        base = path.replace("\\", "/").rstrip("/")
        pats = [pattern] if isinstance(pattern, str) else list(pattern)
        found = []
        for p, (size, mtime) in self.meta.items():
            if not p.startswith(base + "/"):
                continue
            rel = p[len(base) + 1:]
            if any(fnmatch.fnmatch(rel, pat) for pat in pats):
                found.append((p, size, mtime))
        found.sort(key=lambda e: e[2], reverse=True)
        return found


class NoListFilesNode(_BaseNode):
    pass


class FailingListFilesNode(MemoryNode):
    fail_list = True


class GateChannel:
    def __init__(self):
        self.log = []
        self.sent = None
        self.messages = {}
        self.fail_publish = False

    def get_partial_message(self, mid):
        ch = self

        class _P:
            id = mid
            jump_url = f"https://discord/m/{mid}"

            async def edit(self, embed=None):
                if ch.fail_publish:
                    raise commands.discord.HTTPException("publish failed")
                ch.log.append(("partial_edit", mid))
                ch.sent = embed

        return _P()

    async def send(self, embed=None):
        if self.fail_publish:
            raise commands.discord.HTTPException("publish failed")
        self.log.append(("send",))
        self.sent = embed
        self.messages[99] = embed.title if embed else ""
        author = type("A", (), {"id": 1})()
        return type("M", (), {"id": 99, "author": author, "embeds": []})()

    def history(self, limit=50):
        async def gen():
            for mid, title in self.messages.items():
                author = type("A", (), {"id": 1})()
                embeds = [type("E", (), {"title": title})()]
                yield type("M", (), {"id": mid, "author": author, "embeds": embeds})()
        return gen()


class GateServer:
    name = "Public"
    status = None

    def __init__(self, node):
        self.node = node
        self.instance = type("I", (), {"name": "inst"})()


def _cfg(layout="S", **extra):
    return {"saves_dir": BASE, "channel_id": 5, "campaign_name": "C",
            "report_layout": layout, **extra}


def _files(**overrides):
    files = {SAVE: SAVE_BYTES, RANKS: RANKS_BYTES, STATUS: STATUS_BYTES}
    for key, value in overrides.items():
        name = {"save": SAVE, "ranks": RANKS, "status": STATUS}[key]
        if value is None:
            files.pop(name, None)
        else:
            files[name] = value
    return files


def _env(tmp_path, node=None, channel=None, plugin=None, files=None):
    node = node if node is not None else MemoryNode(files if files is not None else _files())
    channel = channel if channel is not None else GateChannel()
    if plugin is None:
        plugin = make_plugin(bot=type("B", (), {"get_channel": lambda self, _: channel})(),
                             _message_ids_file=str(tmp_path / "ids.json"))
    commands._write_self_tested.add(BASE)
    return plugin, node, channel


def _cycle(plugin, node, channel, cfg=None, force=None):
    cfg = cfg or _cfg()
    reads_before, log_before = len(node.reads), len(channel.log)
    asyncio.run(plugin._update_server(GateServer(node), cfg, force=force))
    return node.reads[reads_before:], len(channel.log) - log_before


def _source_reads(reads):
    return [p for p in reads if p in (SAVE, SAVE_B, BACKUP, RANKS, STATUS, WAYPOINTS)]


def _embed_text(embed):
    return "\n".join(str(part) for part in embed_dump(embed))


def test_unchanged_signature_second_cycle_reads_nothing_and_publishes_nothing(tmp_path):
    plugin, node, channel = _env(tmp_path)
    reads1, published1 = _cycle(plugin, node, channel)
    assert published1 == 1 and reads1
    listed_before = len(node.list_calls)

    reads2, published2 = _cycle(plugin, node, channel)
    assert reads2 == []                                   # no read_file at all (status, ranks, .fhc)
    assert published2 == 0                                # no edit, no send
    assert len(node.list_calls) - listed_before == 1      # one metadata poll per due update
    assert channel.messages and channel.log == [("send",)]


@pytest.mark.parametrize("change", ["mtime", "size"])
def test_changed_persistence_file_fetches_only_that_file_and_uses_cached_ranks(tmp_path, change):
    plugin, node, channel = _env(tmp_path)
    _cycle(plugin, node, channel)

    if change == "mtime":
        node.touch(SAVE)
    else:
        node.put(SAVE, SAVE_BYTES + b"\n-- changed\n")

    reads, published = _cycle(plugin, node, channel)
    assert published == 1
    assert _source_reads(reads) == [SAVE]                 # ranks + status served from the gate cache
    assert RANKS not in reads and STATUS not in reads


def test_changed_ranks_only_serves_persistence_from_cache_and_publishes(tmp_path):
    plugin, node, channel = _env(tmp_path)
    _cycle(plugin, node, channel)

    node.put(RANKS, RANKS_BYTES + b"\n-- rank change\n")
    reads, published = _cycle(plugin, node, channel)
    assert published == 1
    assert _source_reads(reads) == [RANKS]
    assert SAVE not in reads and STATUS not in reads


def test_status_changed_to_another_save_picks_it_up_and_reads_the_new_save(tmp_path):
    other = SAVE_BYTES.replace(b'["Points"]=150', b'["Points"]=999')
    node = MemoryNode({SAVE: SAVE_BYTES, SAVE_B: other, RANKS: RANKS_BYTES, STATUS: STATUS_BYTES})
    plugin, node, channel = _env(tmp_path, node=node)
    _cycle(plugin, node, channel)
    assert "S: 150" in _embed_text(channel.sent)

    node.put(STATUS, b"C:\\Games\\DCS\\Missions\\Saves\\foothold_b.lua")
    reads, published = _cycle(plugin, node, channel)
    assert published == 1
    assert _source_reads(reads) == [STATUS, SAVE_B]
    assert "S: 999" in _embed_text(channel.sent)


def test_staged_save_transition_uses_the_backup_and_advances_only_on_success(tmp_path):
    plugin, node, channel = _env(tmp_path)
    _cycle(plugin, node, channel)
    committed = plugin._gate_state[BASE]["signature"]

    # Staged write caught in between: primary gone, backup holds the new content, publish fails.
    backup_bytes = SAVE_BYTES.replace(b'["Points"]=150', b'["Points"]=999')
    node.remove(SAVE)
    node.put(BACKUP, backup_bytes)
    channel.fail_publish = True
    _cycle(plugin, node, channel)
    assert plugin._gate_state[BASE]["signature"] == committed   # failed publish commits nothing

    # Next beat: same staged state, publish succeeds, right (backup) bytes used.
    channel.fail_publish = False
    reads, published = _cycle(plugin, node, channel)
    assert published == 1 and _source_reads(reads) == [SAVE, BACKUP]
    assert "S: 999" in _embed_text(channel.sent)
    staged_sig = plugin._gate_state[BASE]["signature"]
    assert staged_sig != committed

    # Primary returns: never stuck on the staged signature.
    node.put(SAVE, SAVE_BYTES)
    node.remove(BACKUP)
    reads, published = _cycle(plugin, node, channel)
    assert published == 1 and SAVE in reads
    assert "S: 150" in _embed_text(channel.sent)
    assert plugin._gate_state[BASE]["signature"] != staged_sig


def test_forced_refreshes_publish_even_with_unchanged_files(tmp_path):
    plugin, node, channel = _env(tmp_path)
    # first beat: no baseline yet -> runs
    reads, published = _cycle(plugin, node, channel)
    assert published == 1 and reads

    # forced status change / daily reset / manual update: unchanged files still publish
    for reason in ("status change", "daily reset", "manual update"):
        reads, published = _cycle(plugin, node, channel, force=reason)
        assert published == 1, reason

    # rotating multi-group layout: every cycle publishes and the layout rotates
    plugin2, node2, channel2 = _env(tmp_path / "multi")
    cfg = _cfg(layout="R,S")
    titles = []
    for _ in range(3):
        _, published = _cycle(plugin2, node2, channel2, cfg=cfg)
        assert published == 1
        titles.append(tuple(f.name for f in channel2.sent.fields))
    assert titles[0] != titles[1] and titles[0] == titles[2]


def test_due_servers_marks_first_beat_status_change_and_daily_reset_as_forced():
    from test_foothold_report_multinode import _Srv, _plugin
    S = commands.Status
    srv = _Srv("N", "DCS.a", status=S.RUNNING)
    plugin = _plugin({"DCS.a": {"channel_id": 1}}, [srv])
    reset = [_latest_factory()]
    plugin._latest_reset = lambda s: reset[0]
    assert plugin._due_servers([srv]) == [srv]
    assert plugin._due_force[commands._server_key(srv)] == "first beat"

    srv.status = S.PAUSED
    assert plugin._due_servers([srv]) == [srv]
    assert plugin._due_force[commands._server_key(srv)] == "status change"

    reset[0] = reset[0].replace(day=reset[0].day + 1)
    assert plugin._due_servers([srv]) == [srv]
    assert plugin._due_force[commands._server_key(srv)] == "daily reset"


def _latest_factory():
    from datetime import datetime, timezone
    return datetime(2026, 5, 1, tzinfo=timezone.utc)


def test_manual_update_command_runs_even_when_the_gate_would_skip(tmp_path):
    plugin, node, channel = _env(tmp_path)
    _cycle(plugin, node, channel)
    _, published = _cycle(plugin, node, channel)
    assert published == 0

    class _Response:
        async def defer(self, ephemeral=None):
            pass

    class _Followup:
        def __init__(self):
            self.sent = []

        async def send(self, content=None, embed=None, ephemeral=None):
            self.sent.append(content)

    followup = _Followup()
    interaction = type("I", (), {"response": _Response(), "followup": followup})()
    plugin._resolve_server = lambda interaction, param: ("inst", None)
    plugin._server_by_key = lambda key: GateServer(node)
    plugin._is_admin = lambda interaction, key: True
    plugin._merged_cfg = lambda key: _cfg()
    plugin._public_server_name = lambda key: "Public"

    asyncio.run(plugin.update(interaction, None))
    assert len(channel.log) == 2                       # the manual refresh published again
    assert any("updated" in (text or "") for text in followup.sent)


def test_read_or_parse_failure_leaves_the_signature_uncommitted(tmp_path):
    plugin, node, channel = _env(tmp_path)
    _cycle(plugin, node, channel)
    committed = plugin._gate_state[BASE]["signature"]

    node.put(SAVE, SAVE_BYTES + b"\n-- changed\n")
    node.fail_read.add(SAVE)
    with pytest.raises(RuntimeError):
        _cycle(plugin, node, channel)
    assert plugin._gate_state[BASE]["signature"] == committed
    node.fail_read.discard(SAVE)

    # parse failure: the cycle returns without publishing and without committing
    original = commands.parse_zones
    async def boom(*a, **kw):
        raise ValueError("broken parse")
    commands.parse_zones = boom
    try:
        _, published = _cycle(plugin, node, channel)
    finally:
        commands.parse_zones = original
    assert published == 0
    assert plugin._gate_state[BASE]["signature"] == committed

    reads, published = _cycle(plugin, node, channel)
    assert published == 1 and SAVE in reads
    assert plugin._gate_state[BASE]["signature"] != committed


def test_publish_failure_leaves_the_signature_uncommitted_and_retries(tmp_path):
    plugin, node, channel = _env(tmp_path)
    _cycle(plugin, node, channel)
    committed = plugin._gate_state[BASE]["signature"]

    node.put(SAVE, SAVE_BYTES + b"\n-- changed\n")
    channel.fail_publish = True
    reads, published = _cycle(plugin, node, channel)
    assert published == 0 and SAVE in reads
    assert plugin._gate_state[BASE]["signature"] == committed
    channel.fail_publish = False

    reads, published = _cycle(plugin, node, channel)
    assert published == 1 and SAVE in reads
    assert plugin._gate_state[BASE]["signature"] != committed


@pytest.mark.parametrize("node_kind", ["missing", "failing"])
def test_node_without_list_files_or_a_failing_call_uses_the_old_read_path(tmp_path, node_kind):
    kind = {"missing": NoListFilesNode, "failing": FailingListFilesNode}[node_kind]
    node = kind(_files())
    plugin, node, channel = _env(tmp_path, node=node)
    for _ in range(2):
        reads, published = _cycle(plugin, node, channel)
        assert published == 1
        assert SAVE in reads and RANKS in reads and STATUS in reads
    assert plugin._gate_state == {}


def test_missing_save_posts_once_then_skips_unchanged_beats(tmp_path):
    plugin, node, channel = _env(tmp_path, files={RANKS: RANKS_BYTES})
    reads, published = _cycle(plugin, node, channel)
    assert published == 1 and channel.log == [("send",)]
    assert "Campaign not started" in channel.sent.description

    reads, published = _cycle(plugin, node, channel)
    assert reads == [] and published == 0

    # a forced trigger (daily reset / status change) still publishes
    reads, published = _cycle(plugin, node, channel, force="daily reset")
    assert published == 1


from foothold_report_helpers import *  # noqa: F401,F403
from foothold_report_helpers import _fresh_run_state, saves_dir  # noqa: F401
