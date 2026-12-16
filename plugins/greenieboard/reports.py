import discord
import io
import numpy as np
import os
import re

from core import report, utils, get_translation, GraphElement, ReportEnv, Plugin
from matplotlib import colormaps, pyplot as plt
from matplotlib.font_manager import FontProperties
from matplotlib.offsetbox import OffsetImage, AnnotationBbox
from matplotlib.patches import FancyBboxPatch
from matplotlib.textpath import TextPath
from plugins.userstats.filter import StatisticsFilter
from psycopg.rows import dict_row
from typing import cast

from . import ERRORS, DISTANCE_MARKS, GRADES
from ..userstats.highscore import compute_font_size

_ = get_translation(__name__.split('.')[1])

unicorn_image_path = 'unicorn_emoji.png'
this_dir = os.path.dirname(os.path.abspath(__file__))
unicorn_image = plt.imread(os.path.join(this_dir, 'img', unicorn_image_path))


class LSORating(report.EmbedElement):
    async def render(self, landing: dict, config: dict):
        grades = GRADES | config.get('grades', {})
        grade = grades[landing['grade']]
        comment = landing['comment'].replace('/', '')

        self.add_field(name=_("Date/Time"), value=f"{landing['time']:%y-%m-%d %H:%M:%S}")
        self.add_field(name=_("Plane"), value=f"{landing['unit_type']}")
        self.add_field(name=_("Carrier"), value=f"{landing['place']}")

        self.add_field(name=_("Case"), value=f"{landing['trapcase']}")
        self.add_field(name=_("Wire"), value=f"{landing['wire'] or '-'}")
        self.add_field(name=_("Points"), value=f"{landing['points']}")

        self.add_field(name=_("LSO Grade: {}").format(landing['grade'].replace('_', '\\_')), value=grade['grade'],
                       inline=False)
        self.add_field(name=_("LSO Comment"), value=comment.replace('_', '\\_'), inline=False)

        await report.Ruler(self.env).render(ruler_length=28)
        # remove unnecessary blanks
        distance_marks = list(DISTANCE_MARKS.keys())
        elements = []
        for element in [e.strip() for e in comment.split()]:
            def merge(s1: str, s2: str):
                if '(' in s1 and '(' in s2:
                    pos = s1.find(')')
                    substr2 = s2[s2.find('(') + 1:s2.find(')')]
                    s1 = s1[:pos] + substr2 + s1[pos:]
                    s2 = s2.replace('(' + substr2 + ')', '')
                if '_' in s1 and '_' in s2:
                    pos = s1.rfind('_')
                    substr2 = s2[s2.find('_') + 1:s2.rfind('_')]
                    s1 = s1[:pos] + substr2 + s1[pos:]
                    s2 = s2.replace('_' + substr2 + '_', '')
                s1 += s2
                return s1

            if len(elements) == 0:
                elements.append(element)
            else:
                if not any(distance in elements[-1] for distance in distance_marks):
                    elements[-1] = merge(elements[-1], element)
                else:
                    elements.append(element)

        for mark, text in DISTANCE_MARKS.items():
            comments = ''
            for element in elements.copy():
                if mark in element:
                    elements.remove(element)
                    if mark != 'BC':
                        element = element.replace(mark, '')

                    def deflate_comment(_element: str) -> list[str]:
                        retval = []
                        while len(_element):
                            for error in ERRORS.keys():
                                if error in _element:
                                    retval.append(ERRORS[error])
                                    _element = _element.replace(error, '')
                                    break
                            else:
                                self.log.error(f'Element {_element} not found in LSO mapping!')
                                _element = ''
                        return retval

                    little = re.findall(r"\((.*?)\)", element)
                    if len(little):
                        for x in little:
                            for y in deflate_comment(x):
                                comments += '- ' + y + _(' (a little)\n')
                            element = element.replace(f'({x})', '')
                        if not element:
                            continue
                    many = re.findall("_(.*?)_", element)
                    if len(many):
                        for x in many:
                            for y in deflate_comment(x):
                                comments += '- ' + y + _(' (a lot!)\n')
                            element = element.replace(f'_{x}_', '')
                        if not element:
                            continue
                    ignored = re.findall(r"\[(.*?)\]", element)
                    if len(ignored):
                        for x in ignored:
                            for y in deflate_comment(x):
                                comments += '- ' + y + _(' (ignored)\n')
                            element = element.replace(f'[{x}]', '')
                        if not element:
                            continue
                    for y in deflate_comment(element):
                        comments += '- ' + y + '\n'
            if len(comments) > 0:
                self.add_field(name=text, value=comments, inline=False)


class TrapSheet(report.EmbedElement):
    async def render(self, landing: dict):
        async with self.apool.connection() as conn:
            cursor = await conn.execute("SELECT trapsheet FROM traps WHERE id = %s", (landing['id'],))
            trapsheet = (await cursor.fetchone())[0]
            if trapsheet:
                self.env.filename = 'trapsheet.png'
                self.env.buffer = io.BytesIO(trapsheet)
                self.embed.set_image(url='attachment://trapsheet.png')


class HighscoreTraps(report.GraphElement):
    async def render(self, interaction: discord.Interaction, server_name: str, limit: int,
                     flt: StatisticsFilter, include_bolters: bool = False, include_waveoffs: bool = False,
                     bar_labels: bool | None = True):
        sql = """
            SELECT p.discord_id, COALESCE(p.name, 'Unknown') AS name, COUNT(g.*) AS value 
            FROM traps g, missions m, statistics s, players p 
            WHERE g.mission_id = m.id AND s.mission_id = m.id AND g.player_ucid = s.player_ucid 
              AND g.player_ucid = p.ucid AND g.unit_type = s.slot AND g.time BETWEEN s.hop_on AND s.hop_off
        """
        if server_name:
            sql += "AND m.server_name = %(server_name)s"
            self.env.embed.description = utils.escape_string(server_name)
        if not include_bolters:
            sql += " AND g.grade <> 'B'"
        if not include_waveoffs:
            sql += " AND g.grade NOT LIKE 'WO%%'"
        self.env.embed.title = flt.format(self.env.bot) + self.env.embed.title
        sql += ' AND ' + flt.filter(self.env.bot)
        sql += f' GROUP BY 1, 2 ORDER BY 3 DESC LIMIT {limit}'

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                labels = []
                values = []
                await cursor.execute(sql, {"server_name": server_name})
                rows = await cursor.fetchall()
                members = await self.bot.get_members(
                    (r['discord_id'] for r in rows if r['discord_id'] != '-1'), fetch=False)
                for row in rows:
                    member = members.get(int(row['discord_id']))
                    name = member.display_name if member else row['name']
                    labels.insert(0, name)
                    values.insert(0, row['value'])
                num_bars = len(labels)
                self.axes.set_title(_("Traps"), color='white', fontsize=25)
                self.axes.set_xlabel("traps")
                if num_bars > 0:
                    fontsize = compute_font_size(num_bars)
                    bar_height = max(0.75, 3 / num_bars)

                    color_map = colormaps['viridis'].resampled(num_bars)
                    colors = color_map(np.linspace(0, 1, num_bars))
                    self.axes.barh(labels, values, color=colors, label="Traps", height=bar_height)
                    if bar_labels:
                        for c in self.axes.containers:
                            self.axes.bar_label(c, fmt='%d', label_type='edge', padding=2, fontsize=fontsize)
                        self.axes.margins(x=0.1)
                    self.axes.tick_params(axis='y', labelsize=fontsize)
                else:
                    self.axes.set_xticks([])
                    self.axes.set_yticks([])
                    self.axes.text(0, 0, _('No data available.'), ha='center', va='center', rotation=45, size=15)


class GreenieBoard(GraphElement):

    def __init__(self, env: ReportEnv, rows: int, cols: int, row: int | None = 0, col: int | None = 0,
                 colspan: int | None = 1, rowspan: int | None = 1):
        super().__init__(env, rows, cols, row, col, colspan, rowspan)
        self.plugin: Plugin = cast(Plugin, env.bot.cogs.get('GreenieBoard'))

    #: the gap a legend column keeps between its text and the next column's card, in data units
    LEGEND_GUTTER = 0.35
    #: the room the legend's last text keeps before the axes' right edge, in data units
    LEGEND_RIGHT_MARGIN = 0.4

    def add_legend(self, config: dict, start_y, card_size=0.4, font_size=14, num_landings=30,
                   text_color='white'):
        """Draw the grade legend under the board, in column blocks of ``num_columns`` entries.

        A column advances by the width of the widest text it holds, measured on the drawn artists,
        plus the card, the padding and ``LEGEND_GUTTER``. Text is set in points while positions are
        data units, so the measured pixel width is scaled by the axes' own data-per-inch measure.
        ``LEGEND_RIGHT_MARGIN`` is the room the last text keeps before the axes' right edge, so no
        glyph is clipped; it is applied when the axes limits are set. A legend wider than the axes
        widens the figure: its columns always fit inside the axes limits.
        """
        grades = GRADES | config.get('grades', {})
        num_columns = 5 if num_landings < 20 else 3
        padding = 0.2
        x_start = 0
        entries = []
        for key in grades:
            if key == '_n':
                entries.append((key, grades[key]['legend']))
            else:
                entries.append((key, f"{grades[key]['legend']} ({grades[key]['rating']:.1f}) - "
                                     f"{grades[key]['grade']}"))
        blocks = (len(entries) + num_columns - 1) // num_columns

        figure = self.axes.figure
        dpi = figure.dpi

        def data_per_inch() -> float:
            """How many data units an inch of the drawn axes covers."""
            x_limits = self.axes.get_xlim()
            return (x_limits[1] - x_limits[0]) / (self.axes.get_position().width *
                                                 figure.get_size_inches()[0])

        # the texts are drawn first: the width a column has to clear is the width of its glyphs
        texts = []
        for i, (key, text) in enumerate(entries):
            texts.append(self.axes.text(x_start, start_y - (i % num_columns) * (card_size + padding),
                                        text, va='center', ha='left', fontsize=font_size,
                                        color=text_color, clip_on=False))
        # a column is its widest text, its card, its padding and the gutter; the figure has to hold
        # all of them plus the right margin
        width_inches, height_inches = figure.get_size_inches()
        block_width = [0.0] * blocks
        for _ in range(4):
            renderer = figure.canvas.get_renderer()
            scale = data_per_inch()
            widths = [0.0] * blocks
            for i, artist in enumerate(texts):
                block = i // num_columns
                widths[block] = max(widths[block],
                                    artist.get_window_extent(renderer).width / dpi * scale)
            block_width = [width + card_size + padding + self.LEGEND_GUTTER for width in widths]
            needed_inches = (sum(block_width) + self.LEGEND_RIGHT_MARGIN - x_start) / scale
            if needed_inches <= width_inches:
                break
            width_inches = needed_inches
            figure.set_size_inches(width_inches, height_inches)

        offsets = []
        offset = x_start
        for width in block_width:
            offsets.append(offset)
            offset += width

        for i, (key, text) in enumerate(entries):
            x_pos = offsets[i // num_columns]
            y_pos = start_y - (i % num_columns) * (card_size + padding)
            texts[i].set_position((x_pos + card_size + padding, y_pos))

            # Draw the unicorn image if needed
            if key == '_n':
                self.axes.plot(x_pos + card_size / 2, y_pos, 'o', color='black', markersize=10, zorder=3)
            elif key == '_OK_':
                imagebox = OffsetImage(unicorn_image, zoom=1, resample=True)
                ab = AnnotationBbox(imagebox, (x_pos + card_size / 2, y_pos), frameon=False, zorder=3)
                self.axes.add_artist(ab)
            else:
                # Draw colored rectangle for the legend
                rect = FancyBboxPatch((x_pos, y_pos - card_size / 2),
                                      card_size, card_size,
                                      boxstyle=f"round,pad=0.02,rounding_size=0.1",
                                      edgecolor='none', facecolor=grades[key]['color'],
                                      lw=0, zorder=5)
                self.axes.add_patch(rect)


    async def render(self, server_name: str, num_rows: int, num_landings: int, squadron: dict | None = None,
                     theme: str = 'dark', landings_rtl=True):

        title = self.env.embed.title
        self.env.embed.title = ""
        num_columns = num_landings
        row_height = 0.8
        column_width = 0.7
        card_size = 0.5
        text_size = 20
        font_name = None

        sql1 = """
               SELECT g.player_ucid, p.name, g.points, MAX(g.time) AS time
               FROM (SELECT player_ucid,
                            ROW_NUMBER() OVER w AS rn,
                            AVG(points) OVER w  AS points,
                            MAX(time) OVER w    AS time
                     FROM traps
               """
        sql2 = """
               SELECT TRIM(grade) as "grade", night
               FROM traps
               WHERE player_ucid = %(player_ucid)s
               """
        if server_name:
            title = utils.escape_string(server_name)
            sql1 += """
                WHERE mission_id in (
                    SELECT id FROM missions WHERE server_name = %(server_name)s
                )
            """
            sql2 += """
                AND mission_id in (
                    SELECT id FROM missions WHERE server_name = %(server_name)s
                )
            """
        if squadron:
            if self.env.embed.description:
                title += '\n'
            else:
                title = ""
            title += f"Squadron \"{utils.escape_string(squadron['name'])}\""
            if server_name:
                sql1 += " AND "
            else:
                sql1 += " WHERE "
            sql1 += """
                player_ucid IN (
                    SELECT player_ucid FROM squadron_members WHERE squadron_id = %(squadron_id)s
                )
                """
        sql1 += """
                WINDOW w AS (
                    PARTITION BY player_ucid ORDER BY ID DESC ROWS BETWEEN CURRENT ROW AND 9 FOLLOWING
                )
            ) g, players p 
            WHERE g.player_ucid = p.ucid AND g.rn = 1 
            GROUP BY 1, 2, 3 
            ORDER BY 3 DESC LIMIT %(num_rows)s
        """
        sql2 += ' ORDER BY ID DESC LIMIT %(num_landings)s'

        server = self.bot.servers.get(server_name)
        config = self.plugin.get_config(server)
        grades = GRADES | config.get('grades', {})

        if theme == 'light':
            text_color = 'black'
            bg_color = '#F5F5F5'
            odd_row_bg_color = '#D9D9D9'  # For odd rows
        else:
            text_color = 'white'
            bg_color = '#2A2A2A'
            odd_row_bg_color = '#3A3A3A'  # For odd rows

        plt.title(f'{title}', color=text_color, fontsize=30, fontname=font_name)
        plt.gca().set_facecolor(bg_color)

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(sql1, {
                    "server_name": server_name,
                    "num_rows": num_rows,
                    "squadron_id": squadron['id'] if squadron else None
                })
                rows = await cursor.fetchall()

                if not rows:
                    self.axes.axis('off')
                    xlim = self.axes.get_xlim()
                    ylim = self.axes.get_ylim()
                    self.axes.text(
                        (xlim[1] - xlim[0]) / 2 + xlim[0],  # Midpoint of x-axis
                        (ylim[1] - ylim[0]) / 2 + ylim[0],  # Midpoint of y-axis
                        'No traps captured yet.',
                        ha='center', va='center', size=35
                    )
                    return

        # Calculate dynamic figure size based on rows and columns
        max_name_width_points = 0
        font_props = FontProperties(fname=font_name, size=text_size, weight='bold')

        for item in rows:
            member = await self.bot.get_member_by_ucid(item['player_ucid'])
            if member:
                item['name'] = member.display_name

            # TextPath calculates the bounding box from the font geometry itself
            tp = TextPath((0, 0), item['name'], size=text_size, prop=font_props)
            bbox = tp.get_extents()
            width_points = bbox.width

            if width_points > max_name_width_points:
                max_name_width_points = width_points

        # Check "Pilot" header too
        tp_header = TextPath((0, 0), "Pilot", size=text_size, prop=font_props)
        header_width_points = tp_header.get_extents().width

        # 72 points = 1 inch. We add a 40% buffer (1.4x) for visual breathing room.
        pilot_column_width = (max(header_width_points, max_name_width_points) / 72.0) * 1.4

        padding = 1.0  # Padding between columns
        fig_width = pilot_column_width + padding + (
                num_columns * column_width) + 2  # Additional padding on the sides

        legend_height = (5 if num_landings < 20 else 3) * (card_size + 0.2)
        fig_height = (num_rows * row_height) + 2 + legend_height  # Additional padding on the top and bottom

        if num_columns < 20:
            fig_width += 14

        self.env.figure.set_size_inches(fig_width, fig_height)
        # The axes spans the figure width: the report crops the canvas to the axes box, so a figure
        # narrower than its axes would be rescaled on save and the drawn text widths would no
        # longer be the widths of the image.
        self.axes.figure.subplots_adjust(left=0, right=1, bottom=0, top=1)

        rounding_radius = 0.1  # Radius for rounded corners

        # Plot table headers with proper padding
        self.axes.text(0, 0, "Pilot", va='center', ha='left', fontsize=text_size, color=text_color,
                       fontweight='bold', fontname=font_name)
        self.axes.text(pilot_column_width + padding, 0, "AVG", va='center', ha='center', fontsize=text_size,
                       color=text_color, fontweight='bold', fontname=font_name)

        # Add dynamic column headers directly above the card columns
        for j in range(num_columns):
            x_pos = pilot_column_width + padding + 1 + j * (card_size + 0.2) + card_size / 2
            self.axes.text(x_pos, 0, str(j + 1), va='center', ha='center', fontsize=text_size, color=text_color,
                           fontweight='bold', fontname=font_name)

        for i, row in enumerate(rows):
            y_position = -i * row_height - 1

            # Add a light gray background to odd rows
            if i % 2 == 0:
                self.axes.add_patch(plt.Rectangle((-0.5, y_position - row_height / 2), fig_width, row_height,
                                                  color=odd_row_bg_color, zorder=1))

            name = row['name']
            self.axes.text(0, y_position, name, va='center', ha='left', fontsize=text_size, color=text_color,
                           fontweight='bold', fontname=font_name)
            self.axes.text(pilot_column_width + padding, y_position, f'{row["points"]:.1f}', va='center',
                           ha='center',
                           fontsize=text_size, color=text_color, fontname=font_name)

            async with self.apool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cursor:
                    await cursor.execute(sql2, {
                        "player_ucid": row['player_ucid'],
                        "server_name": server_name,
                        "num_landings": num_landings
                    })

                    landings = await cursor.fetchall()
                    if not landings_rtl:
                        landings.reverse()

            for j in range(num_columns):
                x_pos = pilot_column_width + padding + 1 + j * (card_size + 0.2)
                if j < len(landings):
                    grade = landings[j]['grade']

                    # fixing grades...
                    if grade in ['WOP', 'OWO', 'TWO', 'TLU']:
                        grade = 'NC'
                    elif grade == 'WOFD':
                        grade = 'WO'

                    if grade == '_OK_':
                        imagebox = OffsetImage(unicorn_image, zoom=1, resample=True)
                        ab = AnnotationBbox(imagebox, (x_pos + card_size / 2, y_position), frameon=False,
                                            zorder=3)
                        self.axes.add_artist(ab)
                    else:
                        rect = FancyBboxPatch((x_pos, y_position - card_size / 2),
                                              card_size, card_size,
                                              boxstyle="round,pad=0.02,rounding_size=0.1",
                                              edgecolor='none', facecolor=grades[grade]['color'],
                                              lw=0, zorder=2)
                        self.axes.add_patch(rect)
                    # mark night passes
                    if landings[j]['night']:
                        self.axes.plot(x_pos + card_size / 2, y_position, 'o', color='black', markersize=10,
                                       zorder=3)

                else:
                    # Draw true rounded brackets using arcs and lines
                    y_top = y_position + card_size / 2
                    y_bottom = y_position - card_size / 2

                    # Left rounded bracket
                    self.axes.plot([x_pos + rounding_radius, x_pos], [y_top, y_top - rounding_radius],
                                   color='grey', lw=1.5)
                    self.axes.plot([x_pos, x_pos], [y_top - rounding_radius, y_bottom + rounding_radius],
                                   color='grey', lw=1.5)
                    self.axes.plot([x_pos, x_pos + rounding_radius], [y_bottom + rounding_radius, y_bottom],
                                   color='grey', lw=1.5)

                    # Right rounded bracket
                    x_right = x_pos + card_size
                    self.axes.plot([x_right - rounding_radius, x_right], [y_top, y_top - rounding_radius],
                                   color='grey', lw=1.5)
                    self.axes.plot([x_right, x_right], [y_top - rounding_radius, y_bottom + rounding_radius],
                                   color='grey', lw=1.5)
                    self.axes.plot([x_right, x_right - rounding_radius], [y_bottom + rounding_radius, y_bottom],
                                   color='grey', lw=1.5)

        legend_start_y = -row_height * num_rows - 1.5
        # the legend is laid out in data units against the x span the board occupies
        self._bound_x()
        self.add_legend(config=config, start_y=legend_start_y, num_landings=num_landings,
                        text_color=text_color)
        self.axes.axis('off')
        self._bound_axes(right_margin=self.LEGEND_RIGHT_MARGIN)
        self.env.figure.patch.set_facecolor(bg_color)

    def _bound_x(self, margin: float = 0.25) -> None:
        """Set the x limits to the drawn region, with a margin.

        The horizontal extremes of the board are its rectangles and lines, so one measurement
        gives the span the full bounding loop would settle on.
        """
        x0, _, x1, _ = self._drawn_extent()
        self.axes.set_xlim(x0 - margin, x1 + margin)

    def _drawn_extent(self) -> tuple[float, float, float, float]:
        """The data region every artist of the axes occupies."""
        renderer = self.env.figure.canvas.get_renderer()
        to_data = self.axes.transData.inverted()
        boxes = [bbox for bbox in (artist.get_window_extent(renderer) for artist in
                                   [*self.axes.texts, *self.axes.patches, *self.axes.lines,
                                    *self.axes.artists])
                 if bbox.width or bbox.height]
        (x0, y0), (x1, y1) = to_data.transform([[min(b.x0 for b in boxes), min(b.y0 for b in boxes)],
                                                [max(b.x1 for b in boxes), max(b.y1 for b in boxes)]])
        return x0, y0, x1, y1

    def _bound_axes(self, margin: float = 0.25, right_margin: float | None = None) -> None:
        """Set the axes limits to the drawn region, with a margin.

        Text and images keep their point size, so they cover more data units once the limits
        widen: the extent is measured again until the limits stop moving. ``right_margin`` widens
        the horizontal margin on the right, where the legend's last column ends.
        """
        right = margin if right_margin is None else right_margin
        for _ in range(6):
            x0, y0, x1, y1 = self._drawn_extent()
            self.axes.set_xlim(x0 - margin, x1 + right)
            self.axes.set_ylim(y0 - margin, y1 + margin)
