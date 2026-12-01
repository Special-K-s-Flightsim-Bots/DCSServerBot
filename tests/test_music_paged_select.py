"""The music player card reaches every song and every playlist, not the first 25 of each.

The "Pick a song from the list" select was cut at 25 and told the operator to use ``/music play`` for
the rest; the "Pick a playlist to play" select was unbounded and therefore unsendable past 25. Both are
now drawn a page at a time with the ◀ / ``page n/m`` / ▶ row the shared pick prompt uses, and the song
option VALUE stays the index in the FULL song list, so a page only changes which songs are painted.

The REAL ``MusicPlayer`` is driven: ``render()`` builds the card, the paging buttons and the selects'
own callbacks are called as Discord calls them. The music service and the tag reader are doubles.
"""
from __future__ import annotations

import os

import discord
import pytest

from core import ServiceRegistry
from plugins.music import views as music_views
from plugins.music.views import MusicPlayer
from services.music import MusicService
from services.music.radios import Mode

SONGS = [f'song-{index:02d}.mp3' for index in range(30)]
PLAYLISTS = [f'playlist-{index:02d}' for index in range(30)]


# -------------------------------------------------------------------------------------- doubles

class _Response:
    def __init__(self):
        self.defers = 0

    def is_done(self) -> bool:
        return False

    async def defer(self) -> None:
        self.defers += 1

    async def edit_message(self, **kwargs) -> None:
        return None


class _Interaction:
    def __init__(self, *values):
        self.response = _Response()
        self.data = {'values': list(values)}
        self.edited: list[dict] = []

    async def edit_original_response(self, **kwargs) -> None:
        self.edited.append(kwargs)


class _Tag:
    def __init__(self, title):
        self.title = title
        self.artist = 'Artist'
        self.album = 'Album'


class _Log:
    def __init__(self):
        self.warnings: list[str] = []

    def warning(self, message, *args, **kwargs):
        self.warnings.append(message)


class _Service:
    """The music service as the card reads it: recorded calls, no radio and no disk."""

    def __init__(self, songs, playlists, music_dir):
        self.songs = list(songs)
        self.playlists = list(playlists)
        self.music_dir = music_dir
        self.log = _Log()
        self.played: list[str] = []
        self.playlist_set: list[str] = []

    async def get_music_dir(self):
        return self.music_dir

    async def get_songs(self, server, radio_name):
        return list(self.songs)

    async def get_current_song(self, server, radio_name):
        return None

    async def get_current_file(self, server, radio_name):
        return None

    async def get_mode(self, server, radio_name):
        return Mode.REPEAT

    def get_config(self, server, radio_name):
        return {'frequency': '30.0', 'modulation': 'FM', 'coalition': 2, 'volume': '0.5',
                'display_name': 'Jungle Beats', 'mode': 1}

    async def play_song(self, server, radio_name, path):
        self.played.append(path)

    async def stop_radios(self, server, radio_name):
        return None

    async def start_radios(self, server, radio_name):
        return None

    async def set_playlist(self, server, radio_name, playlist):
        self.playlist_set.append(playlist)

    async def skip_song(self, server, radio_name):
        return None

    async def set_mode(self, server, radio_name, mode):
        return None


# ------------------------------------------------------------------------------------- helpers

def _selects(view) -> list[dict]:
    return [component for row in view.to_components() for component in row['components']
            if component.get('type') == 3]


def _select_item(view, index: int):
    """The *index*-th select ITEM of the view (its callback), in the card's own order."""
    items = [item for item in view.children if isinstance(item, discord.ui.Select)]
    return items[index]


def _values(select: dict) -> list[str]:
    return [option['value'] for option in select['options']]


def _button(view, label: str, row: int):
    """The button *label* on row *row*: the card pages two selects, each with its own row."""
    for item in view.children:
        if getattr(item, 'label', None) == label and item.row == row:
            return item
    drawn = [(getattr(item, 'label', None) or type(item).__name__, item.row) for item in view.children]
    raise AssertionError(f'no {label!r} button on row {row}; the card draws {drawn}')


@pytest.fixture
def player(monkeypatch, tmp_path):
    """A real ``MusicPlayer`` over the service double, with the tag reader answering from the name."""
    monkeypatch.setattr(music_views, 'get_tag', lambda path: _Tag(os.path.basename(path)[:-4]))
    saved = []

    async def build(songs=SONGS, playlists=PLAYLISTS):
        service = _Service(songs, playlists, str(tmp_path))
        saved.append(ServiceRegistry._singletons.get(MusicService, None))
        ServiceRegistry._singletons[MusicService] = service
        view = MusicPlayer(object(), 'Radio 1', list(playlists))
        return view, service, await view.render()

    yield build

    for previous in saved:
        if previous is None:
            ServiceRegistry._singletons.pop(MusicService, None)
        else:
            ServiceRegistry._singletons[MusicService] = previous


# --------------------------------------------------------------------------------------- the pins

@pytest.mark.asyncio
async def test_the_song_after_the_first_25_is_painted_on_the_second_page(player):
    view, _, _ = await player()

    song_select = _selects(view)[0]
    assert _values(song_select) == [str(index) for index in range(25)]

    await _button(view, '▶', row=1).callback(_Interaction())

    assert _values(_selects(view)[0]) == [str(index) for index in range(25, 30)], \
        'song 26..30 are reachable — the idx < 25 cut made them unpickable'


@pytest.mark.asyncio
async def test_a_song_picked_on_the_second_page_plays_that_song(player):
    view, service, _ = await player()

    await _button(view, '▶', row=1).callback(_Interaction())
    await _select_item(view, 0).callback(_Interaction('26'))

    assert service.played == [os.path.join(service.music_dir, 'song-26.mp3')], \
        'the option value is the index in the FULL song list, not the page-local one'


@pytest.mark.asyncio
async def test_the_playlist_after_the_first_25_is_painted_on_the_second_page(player):
    view, service, _ = await player()

    playlist_select = _selects(view)[1]
    assert [option['label'] for option in playlist_select['options']] == PLAYLISTS[:25]

    await _button(view, '▶', row=3).callback(_Interaction())

    assert [option['label'] for option in _selects(view)[1]['options']] == PLAYLISTS[25:], \
        'playlist 26..30 are reachable — the unbounded list would not even send'


@pytest.mark.asyncio
async def test_a_playlist_picked_on_the_second_page_is_the_one_that_plays(player):
    view, service, _ = await player()

    await _button(view, '▶', row=3).callback(_Interaction())
    await _select_item(view, 1).callback(_Interaction('playlist-29'))

    assert service.playlist_set == ['playlist-29']


@pytest.mark.asyncio
async def test_25_songs_and_25_playlists_still_draw_two_selects_and_no_paging_row(player):
    """The control: a card one select per list can carry draws no paging row at all."""
    view, _, _ = await player(SONGS[:25], PLAYLISTS[:25])

    assert len(_selects(view)) == 2
    assert _values(_selects(view)[0]) == [str(index) for index in range(25)]
    assert len(_selects(view)[1]['options']) == 25
    assert not [item for item in view.children if getattr(item, 'label', None) in ('◀', '▶')]
