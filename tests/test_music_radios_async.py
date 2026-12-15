"""Pins for the radio's database door: a radio is built without one, and it loads asynchronously.

A radio exists as soon as its config declares it, and the music service is async throughout — so
construction must touch no pool at all and every read goes through the async one. The doubles here
are shaped to prove exactly that: the sync ``pool`` raises on ANY attribute access, and the async
``apool`` records every statement it answers.

No database and no audio pipeline: the store holds the two tables' rows, and the music directory is
a temporary tree of empty files.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import pathlib
import types

import pytest

from services.music.radios import base as base_module
from services.music.radios.base import Mode, Radio

SERVICES = pathlib.Path(__file__).resolve().parents[1] / "services" / "music"


# --------------------------------------------------------------------------- the doubles

class _ExplodingPool:
    """A sync pool that answers nothing: reaching it at all fails the case."""

    def __getattr__(self, name):
        raise AssertionError(f"the sync pool was touched ({name})")


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)
        self.rowcount = -1

    async def fetchall(self):
        return list(self._rows)

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class _Conn:
    """One async connection: records the statement, answers it from the store."""

    def __init__(self, store):
        self._store = store

    async def execute(self, statement, params=None):
        text = " ".join(str(statement).split())
        self._store.statements.append((text, params))
        return _Cursor(self._store.answer(text, params))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _AsyncPool:
    """The async pool: ``connection()`` is an async context manager."""

    def __init__(self, store):
        self._store = store

    def connection(self):
        return _Conn(self._store)


class Store:
    """``music_playlists`` and ``music_radios`` as live rows, in insertion order."""

    def __init__(self, playlists=None, assignments=()):
        self.playlists: dict[str, list[str]] = {name: list(files)
                                                for name, files in (playlists or {}).items()}
        self.assignments: dict[tuple[str, str], str] = {
            (server, radio): playlist for server, radio, playlist in assignments}
        self.statements: list[tuple[str, object]] = []

    def statements_of(self, marker: str) -> list[tuple[str, object]]:
        return [(statement, params) for statement, params in self.statements
                if marker in statement]

    def answer(self, statement: str, params):
        if statement.startswith("SELECT playlist_name FROM music_radios"):
            server, radio = params
            playlist = self.assignments.get((server, radio))
            return [(playlist,)] if playlist is not None else []
        if statement.startswith("SELECT song_file FROM music_playlists WHERE name"):
            return [(file,) for file in self.playlists.get(params[0], [])]
        if statement.startswith("DELETE FROM music_playlists WHERE name = %s AND song_file = %s"):
            name, file = params
            kept = [row for row in self.playlists.get(name, []) if row != file]
            if kept:
                self.playlists[name] = kept
            else:
                self.playlists.pop(name, None)
            return []
        if statement.startswith("INSERT INTO music_radios"):
            server, radio, playlist = params
            self.assignments[(server, radio)] = playlist
            return []
        return []


class _Service:
    """The music service as a radio sees it: an async pool, a music directory, a config."""

    def __init__(self, store, music_dir, config=None):
        self.pool = _ExplodingPool()
        self.apool = _AsyncPool(store)
        self.music_dir = str(music_dir)
        self.log = logging.getLogger("test.music")
        self._config = {"mode": 1, **(config or {})}

    def get_config(self, server, name=None):
        return dict(self._config)


class _Server:
    def __init__(self, name="SRS-1"):
        self.name = name


def _music_dir(tmp_path, folder, names) -> pathlib.Path:
    root = tmp_path / "music"
    for name in names:
        target = root / folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"")
    return root


MODE = types.SimpleNamespace(REPEAT=1, SHUFFLE=2)          # the config's numeric modes


def _radio(tmp_path, store, playlists=None, assignments=(), mode=Mode.REPEAT):
    """A radio built over *store*, with every file of *playlists* present on the disk."""
    names = [name for files in (playlists or {}).values() for name in files]
    root = _music_dir(tmp_path, "", names)
    service = _Service(store, root, config={"mode": mode.value})
    return Radio(service=service, name="Radio 1", server=_Server())


# --------------------------------------------------------------------------- construction

def test_construction_touches_no_pool(tmp_path):
    """A radio is declared in config: building it must not need a database at all."""
    store = Store(playlists={"Rock": ["a.mp3"]}, assignments=[("SRS-1", "Radio 1", "Rock")])
    root = _music_dir(tmp_path, "", ["a.mp3"])
    service = _Service(store, root)

    radio = Radio(service=service, name="Radio 1", server=_Server())

    assert radio.playlist is None
    assert radio.songs == []
    assert radio.idx == 0
    assert store.statements == []


def test_the_radio_holds_no_sync_pool(tmp_path):
    """The sync pool is not even reachable from the radio: nothing can drift back to it."""
    store = Store()
    radio = _radio(tmp_path, store)
    assert not hasattr(radio, "pool")


# --------------------------------------------------------------------------- the load

def test_aload_reads_the_playlist_through_the_async_pool(tmp_path):
    store = Store(playlists={"Rock": ["rock/a.mp3", "rock/b.mp3"]},
                  assignments=[("SRS-1", "Radio 1", "Rock")])
    radio = _radio(tmp_path, store, {"Rock": ["rock/a.mp3", "rock/b.mp3"]})

    asyncio.run(radio.aload())

    assert radio.playlist == "Rock"
    assert radio.songs == ["rock/a.mp3", "rock/b.mp3"]
    assert radio.idx == 0
    assert store.statements_of("SELECT playlist_name FROM music_radios")
    assert store.statements_of("SELECT song_file FROM music_playlists")


def test_aload_on_a_radio_with_no_playlist_reads_no_song(tmp_path):
    store = Store(playlists={"Rock": ["rock/a.mp3"]})
    radio = _radio(tmp_path, store, {"Rock": ["rock/a.mp3"]})

    asyncio.run(radio.aload())

    assert radio.playlist is None
    assert radio.songs == []
    assert store.statements_of("SELECT song_file FROM music_playlists") == []


def test_the_playlist_read_still_carries_its_order_by(tmp_path):
    """``ORDER BY song_id`` is the whole reorder feature: without it a reorder is not audible."""
    store = Store(playlists={"Rock": ["rock/b.mp3", "rock/a.mp3"]},
                  assignments=[("SRS-1", "Radio 1", "Rock")])
    radio = _radio(tmp_path, store, {"Rock": ["rock/a.mp3", "rock/b.mp3"]})

    asyncio.run(radio.aload())

    statement, params = store.statements_of("SELECT song_file FROM music_playlists")[0]
    assert "ORDER BY song_id" in statement
    assert params == ("Rock",)
    # the files come back in the store's order, which is the row order the statement asks for
    assert radio.songs == ["rock/b.mp3", "rock/a.mp3"]


def test_aload_shuffles_a_shuffle_radio_from_the_start(tmp_path):
    store = Store(playlists={"Rock": ["rock/a.mp3", "rock/b.mp3", "rock/c.mp3"]},
                  assignments=[("SRS-1", "Radio 1", "Rock")])
    radio = _radio(tmp_path, store, {"Rock": ["rock/a.mp3", "rock/b.mp3", "rock/c.mp3"]},
                   mode=Mode.SHUFFLE)

    asyncio.run(radio.aload())

    assert sorted(radio.songs) == ["rock/a.mp3", "rock/b.mp3", "rock/c.mp3"]
    assert radio.idx == 0


# --------------------------------------------------------------------------- the write

def test_aset_playlist_writes_through_the_async_pool_and_reloads_the_songs(tmp_path):
    store = Store(playlists={"Rock": ["rock/a.mp3"], "Jazz": ["jazz/c.mp3"]},
                  assignments=[("SRS-1", "Radio 1", "Rock")])
    radio = _radio(tmp_path, store, {"Rock": ["rock/a.mp3"], "Jazz": ["jazz/c.mp3"]})
    asyncio.run(radio.aload())
    assert radio.songs == ["rock/a.mp3"]

    asyncio.run(radio.aset_playlist("Jazz"))

    assert store.assignments[("SRS-1", "Radio 1")] == "Jazz"
    assert radio.playlist == "Jazz"
    assert radio.songs == ["jazz/c.mp3"]
    insert, params = store.statements_of("INSERT INTO music_radios")[-1]
    assert params == ("SRS-1", "Radio 1", "Jazz")
    assert "ON CONFLICT (server_name, radio_name) DO UPDATE" in insert


def test_aset_playlist_reloads_the_songs_even_when_the_name_is_unchanged(tmp_path):
    """A reordered playlist is re-read by the same assignment — the name is not the signal."""
    store = Store(playlists={"Rock": ["rock/a.mp3"]},
                  assignments=[("SRS-1", "Radio 1", "Rock")])
    radio = _radio(tmp_path, store, {"Rock": ["rock/a.mp3", "rock/b.mp3"]})
    asyncio.run(radio.aload())
    assert radio.songs == ["rock/a.mp3"]

    store.playlists["Rock"] = ["rock/b.mp3", "rock/a.mp3"]
    asyncio.run(radio.aset_playlist("Rock"))

    assert radio.songs == ["rock/b.mp3", "rock/a.mp3"]
    assert store.statements_of("INSERT INTO music_radios") == []


def test_aset_playlist_with_a_blank_name_writes_nothing(tmp_path):
    store = Store(assignments=[("SRS-1", "Radio 1", "Rock")],
                  playlists={"Rock": ["rock/a.mp3"]})
    radio = _radio(tmp_path, store, {"Rock": ["rock/a.mp3"]})
    asyncio.run(radio.aload())
    store.statements.clear()

    asyncio.run(radio.aset_playlist(""))

    assert store.statements == []
    assert radio.playlist == "Rock"


# --------------------------------------------------------------------------- reset

def test_reset_stays_synchronous_and_reads_nothing(tmp_path):
    store = Store(playlists={"Rock": ["rock/b.mp3", "rock/a.mp3"]},
                  assignments=[("SRS-1", "Radio 1", "Rock")])
    radio = _radio(tmp_path, store, {"Rock": ["rock/a.mp3", "rock/b.mp3"]})
    asyncio.run(radio.aload())
    store.statements.clear()

    assert not inspect.iscoroutinefunction(Radio.reset)
    radio.reset()

    assert radio.idx == 0
    assert store.statements == []


# --------------------------------------------------------------------------- the source pin

def _source_lines() -> list[tuple[str, int, str]]:
    """Every code line of the music service, comments and blank lines dropped."""
    found: list[tuple[str, int, str]] = []
    for path in sorted(SERVICES.rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            code = line.split("#", 1)[0].strip()
            if code:
                found.append((str(path.relative_to(SERVICES.parents[1])), number, code))
    return found


def _raw_lines() -> list[tuple[str, int, str]]:
    """Every line of the music service as written, comments included."""
    found: list[tuple[str, int, str]] = []
    for path in sorted(SERVICES.rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            found.append((str(path.relative_to(SERVICES.parents[1])), number, line))
    return found


def test_no_sync_pool_use_is_left_in_the_music_service():
    offenders = [f"{path}:{number}: {code}" for path, number, code in _source_lines()
                 if "self.pool" in code]
    assert offenders == []


def test_the_async_todo_is_gone():
    offenders = [f"{path}:{number}" for path, number, line in _raw_lines()
                 if "TODO: async" in line]
    assert offenders == []
