from __future__ import annotations

import asyncio
import discord
import inspect
import logging
import matplotlib
import numpy as np
import os
import pandas as pd
import re
import sys
import threading
import time
import traceback
import uuid
import warnings
import weakref

from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from core import utils
from datetime import timedelta, datetime
from discord import ButtonStyle, Interaction
from io import BytesIO
from matplotlib.axes import Axes
from matplotlib import pyplot as plt
from psycopg.rows import dict_row
from typing import Any, Iterator, TYPE_CHECKING, cast

from .env import ReportEnv
from .errors import UnknownGraphElement, ClassNotFound, TooManyElements, UnknownValue, NothingToPlot
from .__utils import parse_params


if TYPE_CHECKING:
    from services.bot import DCSServerBot

logger = logging.getLogger(__name__)

# ignore glyph warnings on MatPlotLib
warnings.filterwarnings('ignore', category=UserWarning, module='matplotlib')
warnings.filterwarnings('ignore', message='.*glyph.*missing from font.*')

def _escape_matplotlib_label(label: str) -> str:
    return (
        str(label)
        .replace('\\', r'\\')
        .replace('$', r'\$')
    )


__all__ = [
    "df_to_table",
    "ReportElement",
    "EmbedElement",
    "Image",
    "Ruler",
    "Field",
    "Table",
    "Button",
    "GraphElement",
    "MultiGraphElement",
    "Graph",
    "SQLField",
    "SQLTable",
    "SQLRenderedTable",
    "BarChart",
    "SQLBarChart",
    "PieChart",
    "SQLPieChart"
]

_languages = None


#: The one thread a figure is saved on. A plot costs ~0.6 s of GIL-bound CPU, so it never runs on
#: the loop's default executor (DNS, every other ``to_thread``) and never beside another plot.
PLOT_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='report_plot')

#: Held by the plot thread for the whole of one figure's canvas draw and save: matplotlib's renderer
#: and its rcParams are process-global, so two figures must never be inside that window at once.
_PLOT_LOCK = threading.Lock()

#: The lock a report's figure window runs under, per event loop: an ``asyncio.Lock`` binds to the
#: loop that first awaits it, and a process has one loop in production but several under test. The
#: save itself is serialised process-wide by ``PLOT_EXECUTOR`` and ``_PLOT_LOCK``.
_RENDER_LOCKS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def render_lock() -> asyncio.Lock:
    """The plot lock of the running loop, held by every ``Graph.render``."""
    loop = asyncio.get_running_loop()
    lock = _RENDER_LOCKS.get(loop)
    if lock is None:
        lock = _RENDER_LOCKS[loop] = asyncio.Lock()
    return lock


def report_phase(env: ReportEnv) -> str:
    """What the render of *env* was doing when it was last observed."""
    return getattr(env, 'phase', 'data')


def set_report_phase(env: ReportEnv, phase: str) -> None:
    setattr(env, 'phase', phase)


def report_plot_ms(env: ReportEnv) -> float:
    """Wall time the render of *env* has spent inside figures, in milliseconds."""
    return getattr(env, 'plot_ms', 0.0) or 0.0


def add_report_plot_ms(env: ReportEnv, milliseconds: float) -> None:
    setattr(env, 'plot_ms', report_plot_ms(env) + milliseconds)


def report_members_ms(env: ReportEnv) -> float:
    """Wall time the render of *env* has spent inside Discord member lookups, in milliseconds.

    The graph renders its elements concurrently, so the lookups overlap: the figure is the union
    of the windows the render was inside a lookup, never the sum of their durations. It is a part
    of the data/query phase, never an addition to it.
    """
    spans = sorted(getattr(env, 'members_spans', None) or ())
    total = 0.0
    start = end = None
    for begin, finish in spans:
        if end is None or begin > end:
            if end is not None:
                total += end - start
            start, end = begin, finish
        else:
            end = max(end, finish)
    if end is not None:
        total += end - start
    return total * 1000


def _member_spans(env: ReportEnv) -> list[tuple[float, float]]:
    spans = getattr(env, 'members_spans', None)
    if spans is None:
        spans = []
        setattr(env, 'members_spans', spans)
    return spans


@contextmanager
def report_member_lookup(env: ReportEnv) -> Iterator[None]:
    """Charge the wall time of one Discord member lookup to *env*, even when it raises."""
    started = time.perf_counter()
    try:
        yield
    finally:
        _member_spans(env).append((started, time.perf_counter()))


def reset_report_timing(env: ReportEnv) -> None:
    """Forget the phase, the plot time and the member windows of an earlier render of *env*."""
    set_report_phase(env, 'data')
    setattr(env, 'plot_ms', 0.0)
    setattr(env, 'members_spans', [])


def matplotlib_cache_dir() -> str:
    """The directory matplotlib writes its font and renderer caches to."""
    try:
        return matplotlib.get_cachedir()
    except Exception:                                    # pragma: no cover - platform dependent
        return 'unknown'


def warm_plot_path() -> float:
    """Render and discard one small figure; returns the wall time it took, in milliseconds.

    Does what a real figure does on the smallest scale that still pays it: the agg backend, the
    dark style and the report font stack, a 1 x 1 inch canvas with a label at the body size and one
    at the title size (a font match is cached per size as well as per family), a tight PNG save into
    memory, then a close. The first figure of a process pays the font-manager scan, the first font
    matches and the first renderer set-up; this pays it once, off the loop, so a later report does
    not. A failure is logged and never raised: a warm-up may not break the bot.
    """
    started = time.perf_counter()
    figure = None
    try:
        with _PLOT_LOCK:
            plt.switch_backend('agg')
            plt.style.use('dark_background')
            plt.rcParams['axes.facecolor'] = '#2C2F33'
            plt.rcParams['figure.facecolor'] = '#2C2F33'
            plt.rcParams['savefig.facecolor'] = '#2C2F33'
            fonts = get_supported_fonts()
            font_list = [f"Noto Sans {x}" for x in fonts] + ['Arial', 'sans-serif']
            plt.rcParams['font.family'] = font_list
            figure = plt.figure(figsize=(1, 1), dpi=100)
            figure.text(0.5, 0.6, 'warm', ha='center', va='center')
            figure.text(0.5, 0.4, 'warm', ha='center', va='center', fontsize=16)
            buffer = BytesIO()
            try:
                figure.savefig(buffer, format='png', bbox_inches='tight', dpi=100)
            finally:
                buffer.close()
    except Exception:
        logger.warning('The plot path warm-up failed; the first report pays the one-off cost.',
                       exc_info=True)
    finally:
        if figure is not None:
            try:
                plt.close(figure)
            except Exception:                            # pragma: no cover - close of a bad figure
                logger.warning('The plot path warm-up could not close its figure.', exc_info=True)
    return (time.perf_counter() - started) * 1000


def get_supported_fonts() -> set[str]:
    global _languages

    if _languages is None:
        _languages = set()
        if os.path.exists('fonts'):
            for filename in os.listdir('fonts'):
                if filename.startswith("NotoSans"):
                    match = re.search(r"NotoSans(..)-", filename)
                    if match:
                        lang = match.group(1)
                        _languages.add(lang)
    return _languages


def df_to_table(ax: Axes, df: pd.DataFrame, *, col_labels: list[str] = None, fontsize: int | None = 10) -> Axes:
    df = df.copy()
    for col in df.select_dtypes(include='timedelta64[ns]').columns:
        df[col] = df[col].dt.total_seconds().apply(
            lambda sec: utils.convert_time(sec) if not pd.isna(sec) else sec
        )

    ax.axis('off')
    ax.set_frame_on(False)
    table = ax.table(
        cellText=df.values,
        colLabels=df.columns if col_labels is None else col_labels,
        cellLoc='left',
        loc='center',
    )
    table.auto_set_font_size(False)
    if fontsize is None:
        # fall back to the figure’s default
        fontsize = plt.rcParams["font.size"]
    table.set_fontsize(fontsize)

    for i in range(len(df.columns)):
        table.auto_set_column_width(i)

    baseline_fontsize = 10
    scale_factor = fontsize / baseline_fontsize
    table.scale(scale_factor, scale_factor * 1.5)

    for (row, col), cell in table.get_celld().items():
        if row == 0:  # header row
            cell.set_facecolor('#4c9f44')  # dark green
            cell.set_text_props(weight='bold', color='white')
        else:
            # alternate row colors for readability
            bg = '#e8f5e9' if row % 2 else '#ffffff'
            cell.set_facecolor(bg)
            # Determine alignment
            val = df.iloc[row - 1, col]
            if isinstance(val, (int, float, np.number)):
                alignment = 'right'
            elif isinstance(val, (datetime, pd.Timestamp, timedelta)):
                alignment = 'center'
            else:
                # Check if the string looks like a date/time (e.g. from SQL TO_CHAR)
                str_val = str(val)
                if re.match(r'^\d{2}-\d{2}-\d{2}', str_val) or re.match(r'^\d{4}-\d{2}-\d{2}', str_val):
                    alignment = 'center'
                else:
                    alignment = 'left'
            cell.set_text_props(color='black', ha=alignment)

    return ax


class ReportElement(ABC):
    def __init__(self, env: ReportEnv):
        self.env = env
        self.bot: DCSServerBot = env.bot
        self.node = self.bot.node
        self.log = env.bot.log
        self.pool = env.bot.pool
        self.apool = env.bot.apool

    @abstractmethod
    async def render(self, **kwargs) -> None:
        ...


class EmbedElement(ReportElement):
    def __init__(self, env: ReportEnv):
        super().__init__(env)
        self.embed = env.embed

    def add_field(self, *, name: str, value: str, inline=True) -> discord.Embed:
        if len(self.embed.fields) >= 25:
            self.log.warning(f"Can't add field '{name}': too many fields in embed.")
            return self.embed
        if name is None or name == '':
            name = '_ _'
        else:
            name = str(name)
        if len(name) > 256:
            name = name[:252] + ' ...'
        if value is None or value == '':
            value = '_ _'
        else:
            value = str(value)
        if len(value) > 1024:
            value = value[:1020] + ' ...'
        return self.embed.add_field(name=name or '_ _', value=value or '_ _', inline=inline)

    def add_datetime_field(self, name: str, time_obj: datetime):
        if time_obj != datetime(1970, 1, 1):
            if time_obj.year == 9999:
                value = 'never'
            else:
                value = f'<t:{int(time_obj.timestamp())}:R>\n({time_obj.strftime("%y-%m-%d %H:%Mz")})'
            self.add_field(name=f'{name}:', value=value)

    def set_image(self, *, url):
        return self.embed.set_image(url=url)

    @abstractmethod
    async def render(self, **kwargs):
        ...


class Image(EmbedElement):
    async def render(self, url: str):
        self.set_image(url=url)


class Ruler(EmbedElement):
    async def render(self, header: str = '', ruler_length: int = 34, *, text: str | None = None):
        self.add_field(name=utils.print_ruler(header=header, ruler_length=ruler_length),
                       value=text or '_ _', inline=False)


class Field(EmbedElement):
    async def render(self, name: str, value: Any, inline: bool = True, default: str | None = '_ _'):
        self.add_field(name=utils.format_string(name, '_ _', **self.env.params),
                       value=utils.format_string(value, default, **self.env.params), inline=inline)


class Table(EmbedElement):
    async def render(self, values: dict | list[dict], obj: str | None = None, inline: bool = True,
                     ansi_colors: bool | None = False):
        if obj:
            table = self.env.params[obj]
            _values: dict = cast(dict, values.copy())
            values: list[dict] = []
            if isinstance(table, list):
                for row in table:
                    values.append({_values[k]: v for k, v in row.items() if k in _values.keys()})
            elif isinstance(table, dict):
                values.append({_values[k]: v for k, v in table.items() if k in _values.keys()})
        header = None
        cols = ['', '', ''] if not ansi_colors else ['```ansi\n', '```ansi\n', '```ansi\n']
        elements = 0
        for row in values:
            elements = len(row)
            if elements > 3:
                raise TooManyElements(elements)
            if not header:
                header = list(row.keys())
            for i in range(0, elements):
                cols[i] += utils.format_string(str(row[header[i]]), '_ _', **self.env.params) + '\n'
        for i in range(0, elements):
            self.add_field(name=header[i], value=cols[i] + ('```' if ansi_colors else ''), inline=inline)
        if inline:
            for i in range(elements, 3):
                self.add_field(name='_ _', value='_ _')


class Button(ReportElement):
    async def render(self, style: str, label: str, custom_id: str | None = None, url: str | None = None,
                     disabled: bool = False, interaction: Interaction | None = None):
        b = discord.ui.Button(style=ButtonStyle(style), label=label, url=url, disabled=disabled)
        if interaction:
            await b.callback(interaction=interaction)
        if not self.env.view:
            self.env.view = discord.ui.View()
        self.env.view.add_item(b)


class GraphElement(ReportElement):
    def __init__(self, env: ReportEnv, rows: int, cols: int, row: int = 0, col: int = 0,
                 colspan: int = 1, rowspan: int = 1, polar: bool = False):
        super().__init__(env)
        self.axes = plt.subplot2grid((rows, cols), (row, col), colspan=colspan, rowspan=rowspan,
                                     fig=self.env.figure, polar=polar)

    @abstractmethod
    async def render(self, **kwargs):
        ...


class MultiGraphElement(ReportElement):
    def __init__(self, env: ReportEnv, rows: int, cols: int, params: list[dict],
                 wspace: float = 0.5, hspace: float = 0.5):
        super().__init__(env)
        self.axes = []
        self.wspace = wspace
        self.hspace = hspace
        for i in range(0, len(params)):
            colspan = params[i]['colspan'] if 'colspan' in params[i] else 1
            rowspan = params[i]['rowspan'] if 'rowspan' in params[i] else 1
            sharex = params[i]['sharex'] if 'sharex' in params[i] else False
            self.axes.append(plt.subplot2grid((rows, cols), (params[i]['row'], params[i]['col']),
                                              colspan=colspan, rowspan=rowspan, fig=self.env.figure,
                                              sharex=self.axes[-1] if sharex else None,
                                              polar=params[i].get('polar', False)))

        plt.subplots_adjust(wspace=self.wspace, hspace=self.hspace)

    @abstractmethod
    async def render(self, **kwargs):
        ...


class Graph(ReportElement):
    def __init__(
            self,
            env: ReportEnv,
            width: int | str,
            height: int | str,
            cols: int,
            rows: int,
            elements: list[dict],
            wspace: float = 0.5,
            hspace: float = 0.5,
            dpi: int | str = 100,
            facecolor: str | None = '#2C2F33'
    ):
        super().__init__(env)
        plt.switch_backend('agg')
        self.width = width
        self.height = height
        self.cols = cols
        self.rows = rows
        self.elements = elements
        self.wspace = wspace
        self.hspace = hspace
        self.dpi = dpi
        self.facecolor = facecolor

    def _plot(self):
        with _PLOT_LOCK:
            plt.subplots_adjust(wspace=self.wspace, hspace=self.hspace)

            # Ensure table/text layout is finalized before calculating the tight bounding box.
            self.env.figure.canvas.draw()

            # ask the renderer for the tight bounding box
            with warnings.catch_warnings():
                warnings.filterwarnings('ignore', message='.*glyph.*missing from font.*')
                renderer = self.env.figure.canvas.get_renderer()
                tight_bbox = self.env.figure.get_tightbbox(renderer)

            # resize the figure to the tight content area
            fig_w, fig_h = tight_bbox.width, tight_bbox.height
            self.env.figure.set_size_inches(fig_w, fig_h, forward=True)

            # Save with adjusted dimensions while maintaining aspect ratio
            self.env.filename = f'{uuid.uuid4()}.png'
            self.env.buffer = BytesIO()
            # the figure's own facecolor, not the configured one: an element may repaint the figure
            # after construction (a themed report), and the saved pad must match what it painted
            self.env.figure.savefig(
                self.env.buffer,
                format='png',
                bbox_inches='tight',
                facecolor=self.env.figure.get_facecolor(),
                dpi=self.dpi
            )
            self.env.buffer.seek(0)

    async def render(self, **kwargs):
        async with render_lock():
            await self._render(**kwargs)

    async def _render(self, **kwargs):
        plt.style.use('dark_background')
        plt.rcParams['axes.facecolor'] = self.facecolor
        plt.rcParams['figure.facecolor'] = self.facecolor
        plt.rcParams['savefig.facecolor'] = self.facecolor
        fonts = get_supported_fonts()
        font_list = []
        if fonts:
            font_list.extend([f"Noto Sans {x}" for x in fonts])
        font_list.extend(['Arial', 'sans-serif'])
        plt.rcParams['font.family'] = font_list
        if isinstance(self.width, str):
            self.width = float(utils.evaluate(self.width, **kwargs))
        if isinstance(self.height, str):
            self.height = float(utils.evaluate(self.height, **kwargs))
        if isinstance(self.dpi, str):
            self.dpi = float(utils.evaluate(self.dpi, **kwargs))
        # Initialize the figure
        self.env.figure = plt.figure(figsize=(self.width, self.height), dpi=self.dpi)
        try:
            if self.facecolor:
                self.env.figure.set_facecolor(self.facecolor)
                self.env.figure.patch.set_facecolor(self.facecolor)
            tasks = []
            for element in self.elements:
                if 'params' in element:
                    element_args = parse_params(self.env.params, element['params'])
                else:
                    element_args = self.env.params.copy()
                element_class = utils.str_to_class(element['class']) if 'class' in element else None
                if not element_class and 'type' in element:
                    element_class = getattr(sys.modules[__name__], element['type'])
                if element_class:
                    # remove the parameters that are not in the class __init__ signature
                    signature = inspect.signature(element_class.__init__).parameters.keys()
                    class_args = {name: value for name, value in element_args.items() if name in signature}
                    # instantiate the class
                    element_class = element_class(self.env, self.rows, self.cols, **class_args)
                    if isinstance(element_class, (GraphElement, MultiGraphElement)):
                        # remove the parameters that are not in the render methods signature
                        signature = inspect.signature(element_class.render).parameters
                        has_kwargs = any(p.kind == p.VAR_KEYWORD for p in signature.values())
                        if not has_kwargs:
                            render_args = {
                                name: value for name, value in element_args.items() if name in signature.keys()
                            }
                        else:
                            render_args = element_args
                        tasks.append(asyncio.create_task(element_class.render(**render_args)))
                    else:
                        raise UnknownGraphElement(element['class'])
                else:
                    raise ClassNotFound(element['class'])
            # check for any exceptions and print them
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    if not isinstance(result, NothingToPlot):
                        self.log.error("{filename}: Error in Graph\n{stacktrace}".format(
                            filename=self.env.report, stacktrace=''.join(traceback.format_exception(result)))
                        )

            # if the figure was cleared on the way, do not render
            if not self.env.figure:
                return

            # only render the graph if we don't have a rendered graph already attached as a file (image)
            if not self.env.filename:
                set_report_phase(self.env, f'plot {self.env.report}')
                started = time.perf_counter()
                await asyncio.get_running_loop().run_in_executor(PLOT_EXECUTOR, self._plot)
                add_report_plot_ms(self.env, (time.perf_counter() - started) * 1000)
            self.env.embed.set_image(url='attachment://' + os.path.basename(self.env.filename))
            footer = self.env.embed.footer.text
            if footer is None:
                footer = 'Click on the image to zoom in.'
            else:
                footer += '\nClick on the image to zoom in.'
            self.env.embed.set_footer(text=footer)
        finally:
            if self.env.figure:
                plt.close(self.env.figure)
                self.env.figure = None


def _display_no_data(element: EmbedElement, no_data: str | dict, inline: bool):
    if isinstance(no_data, str):
        element.add_field(name='_ _', value=no_data, inline=inline)
    else:
        for name, value in no_data.items():
            element.add_field(name=name, value=value, inline=inline)


class SQLField(EmbedElement):
    async def render(self, sql: str, inline: bool = True, no_data: str | dict | None = None,
                     on_error: dict | None = None):
        try:
            async with self.apool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(utils.format_string(sql, **self.env.params), self.env.params)
                    row: dict | None = await cursor.fetchone()
                    if row:
                        name = list(row.keys())[0]
                        value = row[name]
                        if isinstance(value, datetime):
                            value = value.strftime('%Y-%m-%d %H:%M')
                        self.add_field(name=name, value=value, inline=inline)
                    else:
                        if no_data:
                            _display_no_data(self, no_data, inline)
        except Exception as ex:
            if on_error:
                self.add_field(name=list(on_error.keys())[0],
                               value=utils.format_string(str(list(on_error.values())[0]), ex=ex), inline=inline)
            else:
                raise


class SQLTable(EmbedElement):
    """
    Render the result of an SQL query as a Discord embed.
    Internally, the data is first collected into a pandas DataFrame.
    """
    async def render(
        self,
        sql: str,
        inline: bool = True,
        no_data: str | dict | None = None,
        ansi_colors: bool | None = False,
        on_error: dict | None = None,
    ):
        """
        Parameters
        ----------
        sql : str
            The SQL statement to execute.
        inline : bool | None, default=True
            Whether the embed fields should be rendered inline.
        no_data : str | dict | None
            Message to display if the query returns 0 rows.
        ansi_colors : bool | None, default=False
            Wrap values in ```ansi … ``` if True.
        on_error : dict | None
            Custom error‑handling messages; each key/value pair is rendered
            as a field when an exception occurs.
        """
        try:
            async with self.apool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(
                        utils.format_string(sql, **self.env.params),
                        self.env.params
                    )
                    rows = await cursor.fetchall()

            df = pd.DataFrame(rows)  # rows may be [] → empty DataFrame
            if df.empty:
                if no_data:
                    _display_no_data(self, no_data, False)
                return

            # Helper: format a single value
            def fmt_val(v):
                if isinstance(v, datetime):
                    return v.strftime('%Y-%m-%d %H:%M')
                return str(v)

            # Apply formatting; keep the original dtype for later use
            formatted = df.map(fmt_val)

            for col in formatted.columns:
                # Join rows with a trailing newline (matches the old behavior)
                col_text = '\n'.join(formatted[col]) + '\n'

                # Wrap with ANSI markers if requested
                if ansi_colors:
                    col_text = f'```ansi\n{col_text}```'

                self.add_field(name=col, value=col_text, inline=inline)

            if df.shape[1] % 3 and inline:     # df.shape[1] == number of columns
                missing = 3 - (df.shape[1] % 3)
                for _ in range(missing):
                    self.add_field(name='_ _', value='_ _')

        except Exception as ex:
            if on_error:
                for key, tmpl in on_error.items():
                    self.add_field(
                        name=key,
                        value=utils.format_string(tmpl, ex=ex),
                        inline=inline,
                    )
            else:
                raise


class SQLRenderedTable(GraphElement):
    def __init__(self, env: ReportEnv, rows: int, cols: int, row: int, col: int, colspan: int = 1,
                 rowspan: int = 1, title: str | None = '', color: str | None = None,
                 fontsize: int = 12, show_no_data: bool | None = True):
        super().__init__(env, rows, cols, row, col, colspan, rowspan)
        self.title = title
        self.color = color
        self.fontsize = fontsize
        self.show_no_data = show_no_data

    async def render(self, sql: str, no_data: str = None, **kwargs):
        # ----------------------------------------------------------------
        # 1. Execute the query and fetch *all* rows as a list of dicts
        # ----------------------------------------------------------------
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    utils.format_string(sql, **self.env.params),
                    self.env.params
                )
                rows = await cursor.fetchall()

        # ----------------------------------------------------------------
        # 2. Convert to a DataFrame (empty if no rows)
        # ----------------------------------------------------------------
        df = pd.DataFrame(rows)  # rows may be [] → empty DataFrame

        # ----------------------------------------------------------------
        # 3. Handle the “no data” case early
        # ----------------------------------------------------------------
        if not df.empty or self.show_no_data:

            if df.empty:
                self.axes.set_axis_off()  # hide spines, ticks, grid, and background

                self.axes.text(0.5, 0.5, no_data or 'No data available.',
                               ha='center', va='center',
                               rotation=45, fontsize=self.fontsize,
                               transform=self.axes.transAxes)
                return

            # ----------------------------------------------------------------
            # 4. Prepare each column for the embed
            # ----------------------------------------------------------------
            # Helper: format a single value
            def fmt_val(v):
                if isinstance(v, datetime):
                    return v.strftime('%Y-%m-%d %H:%M')
                return v

            # Apply formatting; keep the original dtype for later use
            formatted = df.map(fmt_val)
            # render the table
            try:
                if self.title:
                    self.axes.set_title(utils.format_string(self.title, **kwargs), color='white',
                                        fontsize=self.fontsize * 1.5)
                self.axes = df_to_table(self.axes, formatted, fontsize=self.fontsize)
            except Exception as ex:
                self.log.exception(ex)
        else:
            self.axes.set_visible(False)


class BarChart(GraphElement):
    def __init__(self, env: ReportEnv, rows: int, cols: int, row: int, col: int, colspan: int = 1,
                 rowspan: int = 1, title: str = '', color: str | None = None,
                 rotate_labels: int = 0, bar_labels: bool | None = False, is_time: bool | None = False,
                 orientation: str = 'vertical', width: float | None = 0.5,
                 show_no_data: bool | None = True):
        super().__init__(env, rows, cols, row, col, colspan, rowspan)
        self.title = title
        self.color = color
        self.rotate_labels = rotate_labels
        self.bar_labels = bar_labels
        self.is_time = is_time
        self.orientation = orientation
        self.width = width
        self.show_no_data = show_no_data

    async def render(self, values: dict[str, float], **kwargs):
        if len(values) or self.show_no_data:
            labels = [_escape_matplotlib_label(label) for label in values.keys()]
            values = list(values.values())
            if self.orientation == 'vertical':
                self.axes.bar(labels, values, width=self.width, color=self.color)
            elif self.orientation == 'horizontal':
                self.axes.barh(labels, values, height=self.width, color=self.color)
            else:
                raise UnknownValue('orientation', self.orientation)
            self.axes.set_title(utils.format_string(self.title, **kwargs), color='white', fontsize=16)
            if self.rotate_labels > 0:
                for label in self.axes.get_xticklabels():
                    label.set_rotation(self.rotate_labels)
                    label.set_horizontalalignment('right')
            if self.bar_labels:
                for c in self.axes.containers:
                    self.axes.bar_label(c, fmt='%.1f h' if self.is_time else '%.1f', label_type='edge', padding=2)
                # increase the padding by 10% to allow the texts
                self.axes.margins(x=0.1)
            if len(values) == 0:
                self.axes.set_xticks([])
                self.axes.text(0, 0, 'No data available.', ha='center', va='center', rotation=45, size=15)
        else:
            self.axes.set_visible(False)


class SQLBarChart(BarChart):
    async def render(self, sql: str, **kwargs):
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(utils.format_string(sql, **self.env.params), self.env.params)
                if cursor.rowcount == 1:
                    await super().render(await cursor.fetchone())
                elif cursor.rowcount > 1:
                    values = {}
                    async for row in cursor:
                        d = list(row.values())
                        values[d[0]] = d[1]
                    await super().render(values)
                else:
                    await super().render({})


class PieChart(GraphElement):
    def __init__(self, env: ReportEnv, rows: int, cols: int, row: int, col: int, colspan: int = 1,
                 rowspan: int = 1, title: str = '', colors: list[str] | None = None,
                 is_time: bool | None = False, show_no_data: bool | None = True, textcolor: str | None = 'black'):
        super().__init__(env, rows, cols, row, col, colspan, rowspan)
        self.title = title
        self.colors = colors
        self.textcolor = textcolor
        self.is_time = is_time
        self.show_no_data = show_no_data

    def func(self, pct, allvals):
        absolute = int(round(pct / 100. * np.sum(allvals)))
        if self.is_time:
            return '{:.1f}%\n({:s}h)'.format(pct, str(timedelta(seconds=absolute)))
        else:
            return '{:.1f}%\n({:d})'.format(pct, absolute)

    async def render(self, values: dict[str, Any], **kwargs):
        values = {k: v for k, v in values.copy().items() if v}
        if len(values) or self.show_no_data:
            labels = list(values.keys())
            values = list(values.values())
            patches, texts, pcts = self.axes.pie(
                values, labels=labels, autopct=lambda pct: self.func(pct, values), colors=self.colors,
                wedgeprops={'linewidth': 3.0, 'edgecolor': 'black'}, normalize=True
            )
            plt.setp(pcts, color=self.textcolor, fontweight='bold')
            self.axes.set_title(utils.format_string(self.title, **kwargs), color='white', fontsize=16)
            self.axes.axis('equal')
            if len(values) == 0:
                self.axes.set_xticks([])
                self.axes.text(0, 0, 'No data available.', ha='center', va='center', rotation=45, size=15)
        else:
            self.axes.set_visible(False)


class SQLPieChart(PieChart):
    async def render(self, sql: str, **kwargs):
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(utils.format_string(sql, **self.env.params), self.env.params)
                if cursor.rowcount == 1:
                    await super().render(await cursor.fetchone())
                elif cursor.rowcount > 1:
                    values = {}
                    async for row in cursor:
                        d = list(row.values())
                        values[d[0]] = d[1]
                    await super().render(values)
                else:
                    await super().render({})
