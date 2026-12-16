import discord
import numpy as np

from core import report
from matplotlib import colormaps
from psycopg.rows import dict_row

from ..userstats.highscore import compute_font_size


class HighscoreCredits(report.GraphElement):

    async def render(self, interaction: discord.Interaction, server_name: str, limit: int,
                     bar_labels: bool | None = True):
        if server_name:
            where = "WHERE cs.server_name = %(server_name)s"
        else:
            where = ""
        sql = f"""
            SELECT DISTINCT p.discord_id, COALESCE(p.name, 'Unknown') AS name, c.points AS value
            FROM players p JOIN credits c ON p.ucid = c.player_ucid
            JOIN campaigns ca ON c.campaign_id = ca.id
            JOIN campaigns_servers cs ON ca.id = cs.campaign_id
            {where}
            ORDER BY 3 DESC 
            LIMIT {limit}
        """

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                labels = []
                values = []
                await cursor.execute(sql, {"server_name": server_name})
                rows = await cursor.fetchall()
                members = await self.bot.get_members((r['discord_id'] for r in rows if r['discord_id'] != '-1'),
                                                     fetch=False)
                for row in rows:
                    member = members.get(int(row['discord_id']))
                    name = member.display_name if member else row['name']
                    labels.insert(0, name)
                    values.insert(0, float(row['value']))

        self.axes.set_title("Credits", color='white', fontsize=25)
        self.axes.set_xlabel("Credits")

        num_bars = len(labels)
        if num_bars > 0:
            fontsize = compute_font_size(num_bars)
            bar_height = max(0.75, 3 / num_bars)

            color_map = colormaps['viridis'].resampled(num_bars)
            colors = color_map(np.linspace(0, 1, num_bars))

            self.axes.barh(labels, values, color=colors, label="TrueSkill", height=bar_height)
            if bar_labels:
                for c in self.axes.containers:
                    self.axes.bar_label(c, fmt='%.1f', label_type='edge', padding=2, fontsize=fontsize)
                self.axes.margins(x=0.1)
            self.axes.tick_params(axis='y', labelsize=fontsize)
        else:
            self.axes.set_xticks([])
            self.axes.set_yticks([])
            self.axes.text(0, 0, 'No data available.', ha='center', va='center', rotation=45, size=15)
