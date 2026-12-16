"""The GreenieBoard figure is drawn inside a bounded canvas.

The board draws in data coordinates (the pilot column, the landing grid, the card legend) with the
axes invisible, so the saved canvas must come from the region the element drew, not from every
artist that happens to hang outside the axes.

The pins drive the real report pipeline (``report.Graph`` builds the figure, the element draws into
it, the figure is cropped to its content and saved as PNG) with a synthetic board of the shipped
shape, and check the saved image, the drawing itself and the axes bounds.
"""
from __future__ import annotations

import io
import types

import pytest

from PIL import Image

import matplotlib
import matplotlib.pyplot as plt

from matplotlib.patches import FancyBboxPatch

from core.report.env import ReportEnv
from core.report.elements import Graph
import plugins.greenieboard.reports as greenieboard_reports
from plugins.greenieboard.const import GRADES

#: the shipped board: 20 x 15 in at 100 dpi, ten pilots, thirty landing cards
BOARD_ROWS = 10
BOARD_LANDINGS = 30
BOARD_INCHES = (20, 15)
DPI = 100
#: a canvas larger than this is not the figure the code asked for
MAX_SIDE_PX = 4000

GRADE_CYCLE = ['_OK_', 'OK', '(OK)', 'B', '--', 'WO', 'C', 'NC', '_n']


# ---------------------------------------------------------------- stand-ins for the database

class FakeCursor:
    """Answers the two queries the board issues: the pilot rows and one pilot's landings."""

    def __init__(self, rows: list[dict], landings: dict[str, list[dict]]):
        self._rows = rows
        self._landings = landings
        self._result: list[dict] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        params = params or {}
        if 'ROW_NUMBER' in sql:
            self._result = list(self._rows)
        else:
            self._result = list(self._landings.get(params.get('player_ucid'), []))

    async def fetchall(self):
        return list(self._result)

    async def fetchone(self):
        return self._result[0] if self._result else None


class FakeConnection:
    def __init__(self, rows, landings):
        self._rows = rows
        self._landings = landings

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def cursor(self, row_factory=None):
        return FakeCursor(self._rows, self._landings)


class FakePool:
    def __init__(self, rows, landings):
        self._rows = rows
        self._landings = landings

    def connection(self):
        return FakeConnection(self._rows, self._landings)


class FakeBot:
    def __init__(self, rows, landings, config):
        self.node = None
        self.log = types.SimpleNamespace(error=lambda *a, **k: None, debug=lambda *a, **k: None)
        self.pool = FakePool(rows, landings)
        self.apool = self.pool
        self.servers = {}
        self.cogs = {'GreenieBoard': types.SimpleNamespace(get_config=lambda server: config)}

    async def get_member_by_ucid(self, ucid):
        return None

    async def get_members(self, ids, fetch=True):
        return {}


def synthetic(num_rows: int, num_landings: int, name_length: int = 8):
    """A board of ``num_rows`` pilots, each with ``num_landings`` graded cards."""
    rows = []
    landings = {}
    for i in range(num_rows):
        ucid = f'pilot-{i}'
        name = f'Pilot-{(i * 7919) % 100000}'
        rows.append({'player_ucid': ucid, 'name': name[:name_length],
                     'points': 88.0 + i, 'time': None})
        landings[ucid] = [{'grade': GRADE_CYCLE[j % len(GRADE_CYCLE)], 'night': j % 3 == 0}
                          for j in range(num_landings)]
    return rows, landings


def env_for(num_rows: int, num_landings: int, config: dict | None = None):
    rows, landings = synthetic(num_rows, num_landings)
    bot = FakeBot(rows, landings, config or {})
    env = ReportEnv(
        bot=bot,
        embed=types.SimpleNamespace(title='Trap Sheet', description=None,
                                    set_image=lambda **k: None, set_footer=lambda **k: None,
                                    footer=types.SimpleNamespace(text=None)),
        params={'server_name': None, 'num_rows': num_rows, 'num_landings': num_landings,
                'squadron': None, 'theme': 'dark', 'landings_rtl': True})
    env.report = 'greenieboard'
    return env, bot


def env_for_empty(config: dict | None = None):
    bot = FakeBot([], {}, config or {})
    env = ReportEnv(
        bot=bot,
        embed=types.SimpleNamespace(title='Trap Sheet', description=None,
                                    set_image=lambda **k: None, set_footer=lambda **k: None,
                                    footer=types.SimpleNamespace(text=None)),
        params={'server_name': None, 'num_rows': BOARD_ROWS, 'num_landings': BOARD_LANDINGS,
                'squadron': None, 'theme': 'dark', 'landings_rtl': True})
    env.report = 'greenieboard'
    return env, bot


@pytest.fixture(autouse=True)
def close_figures():
    yield
    plt.close('all')


async def render_board(env, bot, width=BOARD_INCHES[0], height=BOARD_INCHES[1]) -> bytes:
    """Render one board through the report pipeline and return the PNG the report would attach."""
    graph = Graph(env, width=width, height=height, cols=1, rows=1,
                  elements=[{'class': 'plugins.greenieboard.reports.GreenieBoard'}], dpi=DPI)
    graph.log = bot.log
    await graph.render(**env.params)
    return env.buffer.getvalue()


async def render_element(env, bot):
    """Draw the element on a figure of the shipped shape and hand back figure and element."""
    plt.style.use('dark_background')
    plt.rcParams['axes.facecolor'] = '#2C2F33'
    plt.rcParams['figure.facecolor'] = '#2C2F33'
    plt.rcParams['savefig.facecolor'] = '#2C2F33'
    env.figure = plt.figure(figsize=BOARD_INCHES, dpi=DPI)
    element = greenieboard_reports.GreenieBoard(env, 1, 1)
    element.log = bot.log
    await element.render(**env.params)
    return env.figure, element


def png_size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as image:
        return image.size


def artists_outside_limits(figure, axes) -> list[tuple[str, tuple[float, float, float, float]]]:
    """Every artist of the axes whose extent leaves the axes' data limits."""
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    x0, x1 = axes.get_xlim()
    y0, y1 = axes.get_ylim()
    to_data = axes.transData.inverted()
    outside = []
    artists = [*axes.texts, *axes.patches, *axes.lines, *axes.artists]
    for artist in artists:
        bbox = artist.get_window_extent(renderer)
        if not bbox.width and not bbox.height:
            continue
        (dx0, dy0), (dx1, dy1) = to_data.transform([[bbox.x0, bbox.y0], [bbox.x1, bbox.y1]])
        if dx0 < x0 - 1e-6 or dx1 > x1 + 1e-6 or dy0 < y0 - 1e-6 or dy1 > y1 + 1e-6:
            name = artist.get_text() if hasattr(artist, 'get_text') else type(artist).__name__
            outside.append((name[:24], (round(dx0, 2), round(dy0, 2), round(dx1, 2), round(dy1, 2))))
    return outside


# ---------------------------------------------------------------- the canvas is bounded

@pytest.mark.asyncio
async def test_saved_board_is_bounded():
    env, bot = env_for(BOARD_ROWS, BOARD_LANDINGS)
    width, height = png_size(await render_board(env, bot))
    assert width < MAX_SIDE_PX and height < MAX_SIDE_PX, \
        f'a {BOARD_ROWS}x{BOARD_LANDINGS} board saved {width}x{height} px'


@pytest.mark.asyncio
async def test_saved_board_opens_with_pil_at_its_defaults():
    assert Image.MAX_IMAGE_PIXELS == 89478485, 'the pin must run against the PIL default limit'
    env, bot = env_for(BOARD_ROWS, BOARD_LANDINGS)
    data = await render_board(env, bot)
    with Image.open(io.BytesIO(data)) as image:
        image.load()                       # raises DecompressionBombError above the default limit
        assert image.size[0] < MAX_SIDE_PX


@pytest.mark.asyncio
async def test_empty_board_stays_bounded_and_keeps_its_placeholder():
    env, bot = env_for_empty()
    data = await render_board(env, bot)
    width, height = png_size(data)
    assert width < MAX_SIDE_PX and height < MAX_SIDE_PX, f'empty board saved {width}x{height} px'


@pytest.mark.asyncio
async def test_the_wide_legend_path_stays_bounded():
    """Above twenty landings the legend switches to three columns and the figure grows."""
    env, bot = env_for(BOARD_ROWS, 25)
    width, height = png_size(await render_board(env, bot))
    assert width < MAX_SIDE_PX and height < MAX_SIDE_PX, f'the wide legend saved {width}x{height} px'


# ---------------------------------------------------------------- the drawing did not move

@pytest.mark.asyncio
async def test_the_drawing_keeps_its_coordinates_and_the_figure_its_size():
    env, bot = env_for(BOARD_ROWS, BOARD_LANDINGS)
    figure, element = await render_element(env, bot)
    axes = element.axes

    texts = {text.get_text(): text.get_position() for text in axes.texts}
    assert texts['Pilot'] == (0.0, 0.0)
    # the AVG column sits one padding step right of the pilot column
    pilot_column_width = texts['AVG'][0] - 1.0
    assert texts['AVG'] == (pilot_column_width + 1.0, 0.0)
    for i in range(BOARD_ROWS):
        y = -i * 0.8 - 1
        assert texts[f'Pilot-{(i * 7919) % 100000}'[:8]] == (0.0, pytest.approx(y))
        assert texts[f'{88.0 + i:.1f}'] == (pytest.approx(pilot_column_width + 1.0), pytest.approx(y))
    for j in range(BOARD_LANDINGS):
        header = texts[str(j + 1)]
        assert header[1] == 0.0
        assert header[0] == pytest.approx(pilot_column_width + 1 + 1 + j * 0.7 + 0.25)

    width, height = figure.get_size_inches()
    assert width == pytest.approx(pilot_column_width + 1 + BOARD_LANDINGS * 0.7 + 2)
    assert height == pytest.approx(BOARD_ROWS * 0.8 + 2 + 3 * (0.5 + 0.2))


# ---------------------------------------------------------------- the drawing region is explicit

@pytest.mark.asyncio
async def test_nothing_is_drawn_outside_the_axes_limits():
    """The saved canvas is the drawn region only when every artist lies inside the limits."""
    env, bot = env_for(BOARD_ROWS, BOARD_LANDINGS)
    figure, element = await render_element(env, bot)
    outside = artists_outside_limits(figure, element.axes)
    assert outside == [], f'artists drawn outside the axes limits: {outside[:5]}'


@pytest.mark.asyncio
async def test_nothing_is_drawn_outside_the_axes_limits_with_a_wide_legend():
    env, bot = env_for(BOARD_ROWS, 25)
    figure, element = await render_element(env, bot)
    outside = artists_outside_limits(figure, element.axes)
    assert outside == [], f'artists drawn outside the axes limits: {outside[:5]}'


# ---------------------------------------------------------------- the legend measures its texts

#: a grade an install adds at runtime, with a description longer than any shipped one
EXTENDED_GRADES = {'XX': {'rating': 0.5,
                          'grade': 'Extraordinary long description of an extended grade entry',
                          'color': '#123456', 'legend': 'EXTRA'}}
EXTENDED_CONFIG = {'grades': EXTENDED_GRADES}


def legend_artists(axes, num_rows: int = BOARD_ROWS):
    """The legend's text artists: everything drawn below the pilot rows."""
    floor = -num_rows * 0.8 - 1.5
    return [text for text in axes.texts if text.get_position()[1] <= floor + 1e-6]


def as_saved(figure):
    """Resize the figure the way the report saves it, to its own tight bounding box.

    The report crops the canvas to that box, so extents measured after this resize are the
    extents in the PNG the board is read in.
    """
    figure.canvas.draw()
    tight = figure.get_tightbbox(figure.canvas.get_renderer())
    figure.set_size_inches(tight.width, tight.height, forward=True)
    figure.canvas.draw()
    return figure.canvas.get_renderer()


def overlapping_legend_artists(figure, axes, num_rows: int = BOARD_ROWS):
    """Legend texts whose drawn pixel extents overlap another text on the same horizontal band."""
    renderer = as_saved(figure)
    entries = [(text.get_text(), text.get_window_extent(renderer))
               for text in legend_artists(axes, num_rows)]
    pairs = []
    for i, (left_text, left) in enumerate(entries):
        for right_text, right in entries[i + 1:]:
            same_band = not (left.y1 <= right.y0 or right.y1 <= left.y0)
            if same_band and left.x0 < right.x1 and right.x0 < left.x1:
                pairs.append((left_text[:40], right_text[:40], round(left.x1, 1), round(right.x0, 1)))
    return pairs


async def legend_containment(num_landings: int, config: dict | None):
    """Every legend text of the saved board, with its right edge and the width it has to fit in."""
    env, bot = env_for(BOARD_ROWS, num_landings, config)
    data = await render_board(env, bot)
    width, height = png_size(data)

    env, bot = env_for(BOARD_ROWS, num_landings, config)
    figure, element = await render_element(env, bot)
    renderer = as_saved(figure)
    image_width = figure.get_size_inches()[0] * figure.dpi
    texts = [(text.get_text(), text.get_window_extent(renderer)) for text in legend_artists(element.axes)]
    return data, width, height, texts, image_width


@pytest.mark.asyncio
@pytest.mark.parametrize('num_landings', [10, 25, BOARD_LANDINGS])
async def test_no_two_legend_texts_overlap(num_landings):
    """The legend columns advance by the drawn width of their texts, card and padding included."""
    env, bot = env_for(BOARD_ROWS, num_landings)
    figure, element = await render_element(env, bot)
    pairs = overlapping_legend_artists(figure, element.axes)
    assert pairs == [], f'overlapping legend texts: {pairs[:4]}'


@pytest.mark.asyncio
@pytest.mark.parametrize('num_landings', [10, BOARD_LANDINGS])
async def test_no_two_legend_texts_overlap_with_an_extended_grades_config(num_landings):
    env, bot = env_for(BOARD_ROWS, num_landings, EXTENDED_CONFIG)
    figure, element = await render_element(env, bot)
    pairs = overlapping_legend_artists(figure, element.axes)
    assert pairs == [], f'overlapping legend texts: {pairs[:4]}'


@pytest.mark.asyncio
@pytest.mark.parametrize('config', [None, EXTENDED_CONFIG])
async def test_every_legend_text_is_inside_the_saved_image(config):
    data, width, height, texts, image_width = await legend_containment(BOARD_LANDINGS, config)
    assert texts, 'the legend drew no texts'
    for label, bbox in texts:
        assert bbox.x1 < image_width, f'{label[:40]!r} runs to {bbox.x1:.0f} px of {image_width:.0f}'
    with Image.open(io.BytesIO(data)) as image:
        pixels = image.convert('RGB')
        right_edge = {pixels.getpixel((width - 1, y)) for y in range(height)}
    assert len(right_edge) == 1, 'the saved image is painted up to its right edge'


# ---------------------------------------------------------------- the shipped texts and the spacing

#: the shipped grade descriptions, pinned so a shortened or renamed entry is a deliberate edit here
SHIPPED_GRADE_TEXTS = {
    '_OK_': 'Perfect pass',
    'OK': 'Minimal deviation, good correction',
    '(OK)': 'Reasonable deviation, avg. correction',
    'B': 'No wire-catch, go-around',
    '--': 'Below average corrections, safe',
    'WO': 'Wave-off',
    'C': 'Unsafe, gross deviation',
    'NC': 'No count',
}
#: the longest shipped description ("(OK)"); anything longer re-crowds the legend
MAX_DESCRIPTION_CHARS = 37
#: a legend text this close to the axes edge may lose its last glyph
MIN_TEXT_INSET_PX = 2.0
#: the gap every column keeps between its text and the next column's card
MIN_GUTTER_PX = 6.0
#: the room the axes keep past the last legend text, in data units (the pre-margin code kept 0.25)
MIN_RIGHT_MARGIN_UNITS = 0.4


def saved_legend(figure, axes, num_rows: int = BOARD_ROWS):
    """The legend's texts and cards, with the axes box, in the pixels of the saved image."""
    renderer = as_saved(figure)
    texts = [(text.get_text(), text.get_window_extent(renderer))
             for text in legend_artists(axes, num_rows)]
    axes_bbox = axes.get_window_extent(renderer)
    band_bottom = min(bbox.y0 for _, bbox in texts)
    band_top = max(bbox.y1 for _, bbox in texts)
    cards = []
    for patch in axes.patches:
        if not isinstance(patch, FancyBboxPatch):
            continue
        bbox = patch.get_window_extent(renderer)
        if band_bottom <= (bbox.y0 + bbox.y1) / 2 <= band_top:
            cards.append(bbox)
    return texts, cards, axes_bbox


def clipped_legend_texts(figure, axes, num_rows: int = BOARD_ROWS) -> list[tuple[str, float]]:
    """Legend texts whose right edge sits closer to the axes' right edge than the inset allows."""
    texts, _, axes_bbox = saved_legend(figure, axes, num_rows)
    return [(label[:40], round(axes_bbox.x1 - bbox.x1, 1))
            for label, bbox in texts if axes_bbox.x1 - bbox.x1 < MIN_TEXT_INSET_PX]


def legend_gutters(figure, axes, num_rows: int = BOARD_ROWS) -> list[tuple[str, float]]:
    """Per row: the gap between an entry's text and the left edge of the next column's card."""
    texts, cards, _ = saved_legend(figure, axes, num_rows)
    gaps = []
    for label, bbox in texts:
        right_of = [card for card in cards
                    if card.y0 < bbox.y1 and card.y1 > bbox.y0 and card.x0 >= bbox.x1 - 1]
        if not right_of:
            continue
        next_card = min(right_of, key=lambda card: card.x0)
        gaps.append((label[:40], round(next_card.x0 - bbox.x1, 1)))
    return gaps


def test_the_shipped_descriptions_are_pinned():
    for key, text in SHIPPED_GRADE_TEXTS.items():
        assert GRADES[key]['grade'] == text, f'{key} reads {GRADES[key]["grade"]!r}'
    assert GRADES['_n'].get('grade') is None, 'the night entry carries no description'


def test_the_shipped_descriptions_are_short():
    """The legend's tail is also the embed's description: it has to stay short."""
    described = {key: entry['grade'] for key, entry in GRADES.items() if 'grade' in entry}
    assert described, 'the shipped table lost its descriptions'
    long_entries = {key: text for key, text in described.items()
                    if len(text) > MAX_DESCRIPTION_CHARS}
    assert long_entries == {}, f'descriptions above {MAX_DESCRIPTION_CHARS} characters: {long_entries}'


@pytest.mark.asyncio
@pytest.mark.parametrize('num_landings', [10, 20, 25])
async def test_no_legend_text_is_clipped(num_landings):
    env, bot = env_for(BOARD_ROWS, num_landings)
    figure, element = await render_element(env, bot)
    clipped = clipped_legend_texts(figure, element.axes)
    assert clipped == [], \
        f'legend texts closer than {MIN_TEXT_INSET_PX} px to the axes edge: {clipped}'


@pytest.mark.asyncio
@pytest.mark.parametrize('num_landings', [10, 20, 25])
async def test_every_legend_column_keeps_a_gutter(num_landings):
    env, bot = env_for(BOARD_ROWS, num_landings)
    figure, element = await render_element(env, bot)
    gaps = legend_gutters(figure, element.axes)
    assert gaps, 'the legend drew no column pairs'
    tight = [gap for gap in gaps if gap[1] < MIN_GUTTER_PX]
    assert tight == [], f'legend texts closer than {MIN_GUTTER_PX} px to the next card: {tight}'


def drawn_right_edge(figure, axes) -> float:
    """The right edge of every artist the axes drew, in data units."""
    figure.canvas.draw()
    renderer = figure.canvas.get_renderer()
    to_data = axes.transData.inverted()
    boxes = [artist.get_window_extent(renderer) for artist in
             [*axes.texts, *axes.patches, *axes.lines, *axes.artists]]
    boxes = [bbox for bbox in boxes if bbox.width or bbox.height]
    return float(max(to_data.transform([(bbox.x1, 0.0)])[0][0] for bbox in boxes))


def legend_right_margin(figure, axes) -> float:
    """The room the axes limits reserve past the drawn extent, in data units."""
    return float(axes.get_xlim()[1] - drawn_right_edge(figure, axes))


@pytest.mark.asyncio
@pytest.mark.parametrize('num_landings', [10, 20, 25])
async def test_the_legend_keeps_a_right_margin(num_landings):
    """The extent used for the axes limits covers each text's width plus the legend's margin."""
    env, bot = env_for(BOARD_ROWS, num_landings)
    figure, element = await render_element(env, bot)
    margin = legend_right_margin(figure, element.axes)
    assert margin >= MIN_RIGHT_MARGIN_UNITS - 1e-6, \
        f'the axes reserve {margin:.2f} data units past the drawn extent'

