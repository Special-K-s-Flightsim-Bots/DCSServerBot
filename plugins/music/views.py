import discord
import os

from core import utils, Server, ServiceRegistry, get_translation
from core.utils.discord import SELECT_LIMIT
from discord import SelectOption, ButtonStyle, TextStyle
from discord.ui import View, Select, Button, Modal, TextInput
from functools import partial
from services.music import MusicService
from services.music.radios import Mode

from .utils import get_tag

_ = get_translation(__name__.split('.')[1])


def paged_row(*, page: int, pages: int, row: int, on_prev, on_next) -> list[Button]:
    """The ◀ / ``page n/m`` / ▶ row an embedded select draws when its data spans several pages.

    The labels and glyphs are :class:`core.utils.discord.PagedSelectView`'s own, so an embedded
    select pages like the shared pick prompt does. The status button is disabled: it only states the
    page.
    """
    async def status_only(interaction: discord.Interaction):
        return None

    previous = Button(label='◀', style=ButtonStyle.secondary, row=row, disabled=page <= 0)
    previous.callback = on_prev
    status = Button(label=f'page {page + 1}/{pages}', style=ButtonStyle.secondary, row=row,
                    disabled=True)
    status.callback = status_only
    following = Button(label='▶', style=ButtonStyle.secondary, row=row, disabled=page >= pages - 1)
    following.callback = on_next
    return [previous, status, following]


def page_count(length: int) -> int:
    """The number of :data:`SELECT_LIMIT`-sized pages *length* items need; always at least one."""
    return max(1, -(-length // SELECT_LIMIT))


class MusicPlayer(View):
    #: The action rows the card paints: each select above its own paging row, the buttons below.
    SONG_ROW = 0
    SONG_PAGE_ROW = 1
    PLAYLIST_ROW = 2
    PLAYLIST_PAGE_ROW = 3
    BUTTON_ROW = 4
    #: The page each pick sits on, kept across a re-render and clamped to the list it then draws.
    song_page = 0
    playlist_page = 0

    def __init__(self, server: Server, radio_name: str, playlists: list[str]):
        super().__init__()
        self.radio_name = radio_name
        self.service: MusicService = ServiceRegistry.get(MusicService)
        self.log = self.service.log
        self.server = server
        self.playlists = playlists
        self.songs = self.titles = None
        self.config = None

    async def get_titles(self, songs: list[str]) -> list[str]:
        titles = []
        for x in songs:
            try:
                titles.append(get_tag(os.path.join(await self.service.get_music_dir(), x)).title or x[:-4])
            except OSError:
                self.log.warning(f"Song {x} not found, removed from playlist")
        return titles

    async def render(self) -> discord.Embed:
        if not self.titles:
            self.songs = await self.service.get_songs(self.server, self.radio_name)
            self.titles = await self.get_titles(self.songs)
        self.config = self.service.get_config(self.server, self.radio_name)
        embed = discord.Embed(colour=discord.Colour.blue())
        embed.add_field(name=_("Frequency"), value=f"{self.config['frequency']} {self.config['modulation']}")
        embed.add_field(name=_("Coalition"),
                        value=(_("Red") if self.config['coalition'] == 1 else
                               _("Blue") if self.config['coalition'] == 2 else
                               _("Neutral")))
        embed.title = _("Music Player")
        # THE TAGS COME FROM THE FILE, NOT FROM THE TITLE. `get_current_song` answers the display
        # title, so handing it to the tag reader asked it to open a file named after the song and
        # logged "the tags of <title> could not be read" — and the embed then showed the title's
        # first characters minus four as a fallback.
        current = await self.service.get_current_song(self.server, self.radio_name)
        current_file = await self.service.get_current_file(self.server, self.radio_name)
        if current and current_file:
            tag = get_tag(os.path.join(await self.service.get_music_dir(), current_file))
            title = utils.escape_string(tag.title[:255] if tag.title
                                        else os.path.basename(current_file)[:-4])
            artist = utils.escape_string(tag.artist[:255] if tag.artist else _('n/a'))
            album = utils.escape_string(tag.album[:255] if tag.album else _('n/a'))
            embed.add_field(name=utils.print_ruler(header=_(" Now Playing "), ruler_length=32),
                            value='_ _', inline=False)
            embed.add_field(name=_("Title"), value=title)
            embed.add_field(name=_('Artist'), value=artist)
            embed.add_field(name=_('Album'), value=album)
        embed.add_field(name=utils.print_ruler(header=_(" Playlist "), ruler_length=32), value='_ _', inline=False)
        playlist = []
        for idx, title in enumerate(self.titles):
            playlist.append(
                f"{idx + 1}. - {utils.escape_string(title)}")
        all_songs = '\n'.join(playlist) or _('- empty -')
        embed.add_field(name='_ _', value=all_songs[:1024])
        footer = "▬" * 37 + "\n"
        self.clear_items()
        # Select Song — one page of songs, the rest reached with the paging row
        if self.titles:
            self.draw_songs()
        # Select Playlists — one page of playlists, the rest reached with the paging row
        if self.playlists:
            self.draw_playlists()
        # Play/Stop Button
        # noinspection PyTypeChecker
        button = Button(style=ButtonStyle.primary, row=self.BUTTON_ROW,
                        emoji="⏹️" if await self.service.get_current_song(self.server, self.radio_name) else "▶️")
        button.callback = self.on_play_stop
        self.add_item(button)
        # Skip Button
        # noinspection PyTypeChecker
        button = Button(style=ButtonStyle.primary, emoji="⏩", row=self.BUTTON_ROW)
        button.callback = self.on_skip
        self.add_item(button)
        # Repeat Button
        # noinspection PyTypeChecker
        button = Button(style=ButtonStyle.primary, row=self.BUTTON_ROW,
                        emoji="🔁" if await self.service.get_mode(self.server, self.radio_name) == Mode.REPEAT else "🔂")
        button.callback = self.on_repeat
        self.add_item(button)
        # Edit Button
        # noinspection PyTypeChecker
        button = Button(label="Edit", style=ButtonStyle.secondary, row=self.BUTTON_ROW)
        button.callback = self.on_edit
        self.add_item(button)
        # Quit Button
        # noinspection PyTypeChecker
        button = Button(label="Quit", style=ButtonStyle.red, row=self.BUTTON_ROW)
        button.callback = self.on_cancel
        self.add_item(button)
        if await self.service.get_current_song(self.server, self.radio_name):
            footer += "⏹️ {}".format(_("Stop"))
        else:
            footer += "▶️ {}".format(_("Play"))
        footer += " | ⏩ {} | ".format(_("Skip"))
        if await self.service.get_mode(self.server, self.radio_name) == Mode.SHUFFLE:
            footer += "🔁 {}".format(_("Repeat"))
        else:
            footer += "🔂 {}".format(_("Shuffle"))
        embed.set_footer(text=footer)
        return embed

    def draw_songs(self) -> None:
        """Draw the song pick, one page of at most :data:`SELECT_LIMIT` titles.

        The option VALUE is the song's index in the FULL ``titles`` list, so a page only changes
        which titles are painted; :meth:`play` plays the song that index names.
        """
        pages = page_count(len(self.titles))
        self.song_page = max(0, min(self.song_page, pages - 1))
        start = self.song_page * SELECT_LIMIT
        titles = self.titles or []
        select = Select(placeholder=_("Pick a song from the list"), row=self.SONG_ROW, options=[
            SelectOption(label=title[:25], value=str(index))
            for index, title in enumerate(titles[start:start + SELECT_LIMIT], start=start)
        ])
        select.callback = self.play
        self.add_item(select)
        if pages > 1:
            for item in paged_row(page=self.song_page, pages=pages, row=self.SONG_PAGE_ROW,
                                  on_prev=partial(self.turn_song_page, delta=-1),
                                  on_next=partial(self.turn_song_page, delta=1)):
                self.add_item(item)

    def draw_playlists(self) -> None:
        """Draw the playlist pick, one page of at most :data:`SELECT_LIMIT` playlists.

        A playlist's option value is its own name, so paging changes nothing the callback reads.
        """
        pages = page_count(len(self.playlists))
        self.playlist_page = max(0, min(self.playlist_page, pages - 1))
        start = self.playlist_page * SELECT_LIMIT
        select = Select(placeholder=_("Pick a playlist to play"), row=self.PLAYLIST_ROW, options=[
            SelectOption(label=playlist, value=playlist)
            for playlist in self.playlists[start:start + SELECT_LIMIT]
        ])
        select.callback = self.playlist
        self.add_item(select)
        if pages > 1:
            for item in paged_row(page=self.playlist_page, pages=pages, row=self.PLAYLIST_PAGE_ROW,
                                  on_prev=partial(self.turn_playlist_page, delta=-1),
                                  on_next=partial(self.turn_playlist_page, delta=1)):
                self.add_item(item)

    async def turn_song_page(self, interaction: discord.Interaction, delta: int):
        """Turn the song pick's page; the re-render keeps the page it turned to."""
        self.song_page += delta
        await interaction.response.defer()
        await interaction.edit_original_response(view=self, embed=await self.render())

    async def turn_playlist_page(self, interaction: discord.Interaction, delta: int):
        """Turn the playlist pick's page; the re-render keeps the page it turned to."""
        self.playlist_page += delta
        await interaction.response.defer()
        await interaction.edit_original_response(view=self, embed=await self.render())

    def edit(self) -> Modal:
        class EditModal(Modal, title=_("Change Settings for {}").format(self.radio_name)):
            # noinspection PyTypeChecker
            frequency = TextInput(label=_('Frequency (xxx.xx)'), style=TextStyle.short, required=True,
                                  default=self.config['frequency'], min_length=4, max_length=6)
            # noinspection PyTypeChecker
            modulation = TextInput(label=_('Modulation (AM | FM)'), style=TextStyle.short, required=True,
                                   default=self.config['modulation'], min_length=2, max_length=2)
            # noinspection PyTypeChecker
            volume = TextInput(label=_('Volume'), style=TextStyle.short, required=True,
                               default=self.config['volume'], min_length=1, max_length=3)
            # noinspection PyTypeChecker
            coalition = TextInput(label=_('Coalition (1=red | 2=blue)'), style=TextStyle.short, required=True,
                                  default=self.config['coalition'], min_length=1, max_length=2)
            # noinspection PyTypeChecker
            display_name = TextInput(label=_('Display Name'), style=TextStyle.short, required=True,
                                     default=self.config['display_name'], min_length=3, max_length=30)

            async def on_submit(derived, interaction: discord.Interaction):
                # noinspection PyUnresolvedReferences
                await interaction.response.defer()
                self.config['frequency'] = derived.frequency.value
                if derived.modulation.value.upper() in ['AM', 'FM']:
                    self.config['modulation'] = derived.modulation.value.upper()
                else:
                    raise ValueError(_("Modulation must be one of AM | FM!"))
                self.config['volume'] = derived.volume.value
                if derived.coalition.value.isnumeric() and int(derived.coalition.value) in range(1, 3):
                    self.config['coalition'] = derived.coalition.value
                else:
                    raise ValueError(_("Coalition must be 1 or 2!"))
                self.config['display_name'] = derived.display_name.value
                # write the config
                await self.service.set_config(self.server, self.radio_name, self.config)
                await self.service.stop_radios(self.server, self.radio_name)
                await self.service.start_radios(self.server, self.radio_name)

            async def on_error(self, interaction: discord.Interaction, error: Exception, /) -> None:
                await interaction.followup.send(error.__str__(), ephemeral=True)

        return EditModal()

    async def play(self, interaction: discord.Interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.defer()
        await self.service.stop_radios(self.server, self.radio_name)
        await self.service.play_song(self.server, self.radio_name,
                                     os.path.join(await self.service.get_music_dir(),
                                                  self.songs[int(interaction.data['values'][0])]))
        await self.service.start_radios(self.server, self.radio_name)
        await interaction.edit_original_response(view=self, embed=await self.render())

    async def playlist(self, interaction: discord.Interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.defer()
        running = await self.service.get_current_song(self.server, self.radio_name)
        if running:
            await self.service.stop_radios(self.server, self.radio_name)
        await self.service.set_playlist(self.server, self.radio_name, interaction.data['values'][0])
        self.titles = None
        if running:
            await self.service.start_radios(self.server, self.radio_name)
        await interaction.edit_original_response(view=self, embed=await self.render())

    async def on_play_stop(self, interaction: discord.Interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.defer()
        if await self.service.get_current_song(self.server, self.radio_name):
            await self.service.stop_radios(self.server, self.radio_name)
        else:
            await self.service.start_radios(self.server, self.radio_name)
        embed = await self.render()
        await interaction.edit_original_response(embed=embed, view=self)

    async def on_skip(self, interaction: discord.Interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.defer()
        await self.service.skip_song(self.server, self.radio_name)
        embed = await self.render()
        await interaction.edit_original_response(embed=embed, view=self)

    async def on_repeat(self, interaction: discord.Interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.defer()
        await self.service.stop_radios(self.server, self.radio_name)
        if await self.service.get_mode(self.server, self.radio_name) == Mode.SHUFFLE:
            await self.service.set_mode(self.server, self.radio_name, Mode.REPEAT)
        else:
            await self.service.set_mode(self.server, self.radio_name, Mode.SHUFFLE)
        await self.service.start_radios(self.server, self.radio_name)
        embed = await self.render()
        await interaction.edit_original_response(embed=embed, view=self)

    async def on_edit(self, interaction: discord.Interaction):
        try:
            modal = self.edit()
            # noinspection PyUnresolvedReferences
            await interaction.response.send_modal(modal)
            if not await modal.wait():
                embed = await self.render()
                await interaction.edit_original_response(embed=embed, view=self)
        except Exception as ex:
            self.log.exception(ex)

    async def on_cancel(self, interaction: discord.Interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.defer()
        self.stop()
