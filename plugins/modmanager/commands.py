import aiohttp
import discord
import os

from core import Status, Plugin, utils, Server, ServiceRegistry, PluginInstallationError, Group, get_translation, \
    ServerUploadHandler
from discord import SelectOption, app_commands, ButtonStyle, TextStyle
from discord.ext import commands
from core.utils.discord import SELECT_LIMIT
from discord.ui import View, Select, Button, Modal, TextInput, Label
from functools import partial
from services.bot import DCSServerBot
from services.modmanager import ModManagerService, Folder
from services.modmanager.service import _strip_tag_prefix
from typing import cast

_ = get_translation(__name__.split('.')[1])

WARNING_ICON = "https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot/blob/master/images/warning.png?raw=true"


async def get_installed_mods(service: ModManagerService, server: Server) -> list[tuple[Folder, str, str]]:
    installed = []
    for folder in Folder:
        reference = server if folder == Folder.SavedGames else server.node
        _mods = [(folder, x, y) for x, y in await service.get_installed_packages(reference, folder)]
        if _mods:
            installed.extend(_mods)
    return sorted(installed)


async def get_available_mods(
        interaction: discord.Interaction, service: ModManagerService, server: Server
) -> list[tuple[Folder, str, str]]:
    available = []
    config = service.get_config(server)
    for folder in Folder:
        if folder == Folder.RootFolder and utils.is_restricted(interaction):
            continue
        packages = []
        for x in os.listdir(os.path.expandvars(config[folder.value])):
            if x.startswith('.') or x.casefold() in ['desktop.ini']:
                continue
            package, version = service.parse_filename(x)
            if package:
                packages.append((folder, package, version))
            else:
                service.log.warning(f"{x} could not be parsed!")
        if packages:
            available.extend(packages)
    return sorted(set(available) - set(await get_installed_mods(service, server)))


async def installed_mods_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    service = cast(ModManagerService, ServiceRegistry.get(ModManagerService))
    try:
        server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
        if not server:
            return []
        return [
            app_commands.Choice[str](name=name + f'_v{version}', value=f"{folder.value}/{name}/{version}")
            for folder, name, version in sorted(await get_installed_mods(service, server))
            if not current or current.casefold() in name.casefold()
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def available_mods_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    service = cast(ModManagerService, ServiceRegistry.get(ModManagerService))
    try:
        server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
        if not server:
            return []
        return [
            app_commands.Choice[str](name=name, value=f"{folder.value}/{name}")
            for folder, name in sorted(set(
                (folder, name) for folder, name, _ in await get_available_mods(interaction, service, server))
            )
            if not current or current.casefold() in name.casefold()
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def available_versions_autocomplete(interaction: discord.Interaction,
                                          current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    service = ServiceRegistry.get(ModManagerService)
    try:
        server: Server = await utils.ServerTransformer().transform(interaction, interaction.namespace.server)
        if not server:
            return []
        try:
            folder, mod = interaction.namespace.mod.split('/')
        except (ValueError, AttributeError):
            return []
        return [
            app_commands.Choice[str](name=version, value=version)
            for version in sorted(await service.get_available_versions(server, Folder(folder), mod), reverse=True)
            if not current or current.casefold() in version.casefold()
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


async def repo_version_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    if not await interaction.command._check_can_run(interaction):
        return []
    service = ServiceRegistry.get(ModManagerService)
    try:
        repo = interaction.namespace.url

        if not repo or not utils.is_github_repo(repo):
            return []
        return [
            app_commands.Choice[str](name=version, value=version)
            for version in sorted(await service.get_repo_versions(repo), reverse=True)
            if not current or current.casefold() in version.casefold()
        ][:25]
    except Exception as ex:
        interaction.client.log.exception(ex)
        return []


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


class PackageView(View):
    """The mod manager card: the installed/available lists and the two package picks.

    Each pick holds one page of at most :data:`SELECT_LIMIT` packages, with the ◀ / ``page n/m`` / ▶
    row the shared pick prompt uses, above the card's buttons. The option VALUE is the package's index
    in the FULL ``available`` / ``installed`` list, so a page only changes which packages are painted.
    The page a pick sits on survives the re-render an install or uninstall triggers, clamped to the
    list the refresh brought.
    """

    INSTALL_ROW = 0
    INSTALL_PAGE_ROW = 1
    UNINSTALL_ROW = 2
    UNINSTALL_PAGE_ROW = 3
    BUTTON_ROW = 4

    def __init__(self, plugin, server: Server, embed: discord.Embed,
                 installed: list[tuple[Folder, str, str]],
                 available: list[tuple[Folder, str, str]]):
        super().__init__()
        self.plugin = plugin
        self.server = server
        self.installed = installed
        self.available = available
        self.embed = embed
        #: The page each pick sits on, kept across a re-render and clamped to the list it then draws.
        self.install_page = 0
        self.uninstall_page = 0

    @property
    def service(self) -> ModManagerService:
        return self.plugin.service

    async def shutdown(self, interaction: discord.Interaction):
        await interaction.response.defer()
        self.embed.set_footer(text=_("Shutting down {}, please wait ...").format(self.server.name))
        await interaction.edit_original_response(embed=self.embed)
        await self.server.shutdown()
        await self.render()
        await interaction.edit_original_response(embed=self.embed, view=self)

    async def render(self):
        self.embed.clear_fields()
        if self.installed:
            self.embed.add_field(name='_ _', value=_('**The following mods are currently installed:**'),
                                 inline=False)
            packages = versions = update = ''
            for i in range(0, len(self.installed)):
                packages += self.installed[i][1] + '\n'
                versions += self.installed[i][2] + '\n'
                latest = await self.service.get_latest_version({"source": self.installed[i][0],
                                                               "name": self.installed[i][1]})
                if latest and _strip_tag_prefix(latest) != _strip_tag_prefix(self.installed[i][2]):
                    update += latest + '\n'
                else:
                    update += '_ _\n'
            self.embed.add_field(name=_('Mod'), value=packages[:1024])
            self.embed.add_field(name=_('Version'), value=versions[:1024])
            self.embed.add_field(name=_('Update'), value=update[:1024])
            if len(packages) > 1024 or len(versions) > 1024 or len(update) > 1024:
                self.embed.set_footer(text=_("List was truncated."))
        else:
            self.embed.add_field(name='_ _', value=_('There are no mods installed.'), inline=False)

        self.clear_items()
        if self.available and self.server.status == Status.SHUTDOWN:
            self.draw_select(self.available, placeholder=_("Select a mod to install / update"),
                             callback=self.install, row=self.INSTALL_ROW,
                             page_row=self.INSTALL_PAGE_ROW, page_attr='install_page')
        if self.installed and self.server.status == Status.SHUTDOWN:
            self.draw_select(self.installed, placeholder=_("Select a mod to uninstall"),
                             callback=self.uninstall, row=self.UNINSTALL_ROW,
                             page_row=self.UNINSTALL_PAGE_ROW, page_attr='uninstall_page')
        # noinspection PyTypeChecker
        button = Button(label=_("Download"), style=ButtonStyle.primary, row=self.BUTTON_ROW)
        button.callback = self.download
        self.add_item(button)
        if self.server.status != Status.SHUTDOWN:
            # noinspection PyTypeChecker
            button = Button(label=_("Shutdown"), style=ButtonStyle.secondary, row=self.BUTTON_ROW)
            button.callback = self.shutdown
            self.add_item(button)
            self.embed.set_footer(
                text=_("Server {} needs to be shut down to change mods.").format(self.server.name),
                icon_url=WARNING_ICON)
        # noinspection PyTypeChecker
        button = Button(label=_("Quit"), style=ButtonStyle.red, row=self.BUTTON_ROW)
        button.callback = self.cancel
        self.add_item(button)

    def draw_select(self, packages: list[tuple[Folder, str, str]], *, placeholder: str, callback,
                    row: int, page_row: int, page_attr: str) -> None:
        """Draw one package pick over ONE page of *packages*, plus its paging row when paged."""
        pages = page_count(len(packages))
        page = max(0, min(getattr(self, page_attr), pages - 1))
        setattr(self, page_attr, page)
        start = page * SELECT_LIMIT
        select = Select(placeholder=placeholder, row=row, options=[
            SelectOption(label=package[1] + '_' + package[2], value=str(index))
            for index, package in enumerate(packages[start:start + SELECT_LIMIT], start=start)
        ])
        select.callback = callback
        self.add_item(select)
        if pages > 1:
            on_turn = partial(self.turn_page, page_attr=page_attr)
            for item in paged_row(page=page, pages=pages, row=page_row,
                                  on_prev=partial(on_turn, delta=-1),
                                  on_next=partial(on_turn, delta=1)):
                self.add_item(item)

    async def turn_page(self, interaction: discord.Interaction, delta: int, *, page_attr: str):
        """Turn one pick's page; the re-render keeps the page it turned to."""
        setattr(self, page_attr, getattr(self, page_attr) + delta)
        await interaction.response.defer()
        await self.render()
        await interaction.edit_original_response(embed=self.embed, view=self)

    async def install(self, interaction: discord.Interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.defer()
        try:
            folder, package, version = self.available[int(interaction.data['values'][0])]
            current = await self.service.get_installed_package(self.server, folder, package)
            if current:
                self.embed.set_footer(text=_("Updating mod {}, please wait ...").format(package))
                await interaction.edit_original_response(embed=self.embed)
                if not await self.service.uninstall_package(self.server, folder, package, current):
                    self.embed.set_footer(
                        text=_("Mod {mod}_v{version} could not be uninstalled!").format(
                            mod=package, version=version), icon_url=WARNING_ICON)
                    await interaction.edit_original_response(embed=self.embed)
                elif not await self.service.install_package(self.server, folder, package, version):
                    self.embed.set_footer(
                        text=_("Mod {mod}_v{version} could not be installed!").format(
                            mod=package, version=version), icon_url=WARNING_ICON)
                    await interaction.edit_original_response(embed=self.embed)
                else:
                    self.embed.set_footer(text=_("Mod {} updated.").format(package))
                    self.installed = await get_installed_mods(self.service, self.server)
                    self.available = await get_available_mods(interaction, self.service, self.server)
                    await self.render()
            else:
                self.embed.set_footer(text=_("Installing mod {}, please wait ...").format(package))
                await interaction.edit_original_response(embed=self.embed)
                if not await self.service.install_package(self.server, folder, package, version):
                    self.embed.set_footer(text=_("Installation of mod {} failed.").format(package),
                                          icon_url=WARNING_ICON)
                else:
                    self.embed.set_footer(text=_("Mod {} installed.").format(package))
                    self.installed = await get_installed_mods(self.service, self.server)
                    self.available = await get_available_mods(interaction, self.service, self.server)
                    await self.render()
            await interaction.edit_original_response(embed=self.embed, view=self)
        except Exception as ex:
            self.plugin.log.exception(ex)

    async def uninstall(self, interaction: discord.Interaction):
        # noinspection PyUnresolvedReferences
        await interaction.response.defer()
        folder, mod, version = self.installed[int(interaction.data['values'][0])]
        self.embed.set_footer(text=_("Uninstalling mod {}, please wait ...").format(mod))
        await interaction.edit_original_response(embed=self.embed)
        if not await self.service.uninstall_package(self.server, folder, mod, version):
            self.embed.set_footer(
                text=_("Mod {mod}_v{version} could not be uninstalled!").format(mod=mod, version=version),
                icon_url=WARNING_ICON)
        else:
            self.embed.set_footer(text=_("Mod {} uninstalled.").format(mod))
            self.installed = await get_installed_mods(self.service, self.server)
            self.available = await get_available_mods(interaction, self.service, self.server)
            await self.render()
        await interaction.edit_original_response(embed=self.embed, view=self)

    async def download(self, interaction: discord.Interaction):
        class UploadModal(Modal, title=_("Download a new Mod")):
            url = Label(
                text=_("URL / GitHub Repo"),
                component=TextInput(
                    placeholder='https://github.com/...',
                    style=TextStyle.short,
                    required=True
                )
            )
            dest = Label(
                text=_("Destination"),
                component=Select(
                    options=[
                        SelectOption(label='Saved Games', value='S', default=True),
                        SelectOption(label='Root Folder', value='R')
                    ]
                )
            )
            version = Label(
                text=_("Version"),
                component=TextInput(
                    style=TextStyle.short,
                    required=False,
                    default='latest'
                )
            )

            async def on_submit(_, interaction: discord.Interaction) -> None:
                await interaction.response.defer()

        async def download(modal: UploadModal):
            url = modal.url.component.value
            version = modal.version.component.value

            if utils.is_valid_url(url):
                folder = Folder.RootFolder if modal.dest.component.values[0] == 'R' else Folder.SavedGames
                if utils.is_github_repo(url):
                    if await self.service.download_from_repo(url, folder, version=version):
                        raise ValueError(_("Multiple returns, use /{group} {name} instead.").format(
                            group=self.plugin.mods.name,
                            name=self.plugin.download.name
                        ))
                else:
                    await self.service.download(url, folder, "")
            else:
                raise ValueError(_("Not a valid URL!"))

        modal = UploadModal()
        await interaction.response.send_modal(modal)
        if not await modal.wait():
            url = modal.url.component.value
            if not utils.is_valid_url(url):
                self.embed.set_footer(text=_("{} is not a valid URL!").format(url),
                                      icon_url=WARNING_ICON)
            else:
                self.embed.set_footer(text=_("Downloading {}, please wait ...").format(
                    os.path.basename(url)))
                for child in self.children:
                    child.disabled = True
                await interaction.edit_original_response(embed=self.embed, view=self)
                try:
                    await download(modal)
                    self.embed.remove_footer()
                    self.available = await get_available_mods(interaction, self.service, self.server)
                except aiohttp.client_exceptions.ClientResponseError as ex:
                    self.plugin.log.error(f"{ex.code}: {url} {ex.message}")
                    self.embed.set_footer(text=f"{ex.code}: {ex.message}", icon_url=WARNING_ICON)
                except ValueError as ex:
                    self.embed.set_footer(text=_("Error: {}").format(str(ex)), icon_url=WARNING_ICON)
                except Exception as ex:
                    self.plugin.log.exception(ex)
                    self.embed.set_footer(text=_("Error: {}").format(ex.__class__.__name__),
                                          icon_url=WARNING_ICON)
                for child in self.children:
                    child.disabled = False
                await self.render()
            await interaction.edit_original_response(embed=self.embed, view=self)

    async def cancel(self, _: discord.Interaction):
        self.stop()


class ModManager(Plugin):

    def __init__(self, bot: DCSServerBot):
        super().__init__(bot)
        if (os.path.exists(os.path.join(self.node.config_dir, 'plugins', 'modmanager.yaml')) and
                not os.path.exists(os.path.join(self.node.config_dir, 'services', 'modmanager.yaml'))):
            self.log.warning(
                f"  => ModManager: your modmanager.yaml belongs into {self.node.config_dir}/services/modmanager.yaml, "
                f"not in {self.node.config_dir}/plugins!")
        self._service = None

    @property
    def service(self) -> ModManagerService:
        if not self._service:
            self._service = ServiceRegistry.get(ModManagerService)
            if not self._service:
                raise PluginInstallationError(plugin=self.plugin_name, reason='ModManager service not loaded.')
        return self._service

    # New command group "/mods"
    mods = Group(name="mods", description=_("Commands to manage custom mods in your DCS server"))

    @mods.command(description=_('manage mods'))
    @app_commands.guild_only()
    @utils.app_has_roles(['Admin'])
    async def manage(self, interaction: discord.Interaction,
                     server: app_commands.Transform[Server, utils.ServerTransformer(
                         status=[Status.RUNNING, Status.PAUSED, Status.STOPPED, Status.SHUTDOWN])]):
        embed = discord.Embed(title=_("Mod Manager"), color=discord.Color.blue())
        embed.description = _("Install or uninstall mods to {}").format(server.name)
        view = PackageView(self, server, embed,
                           installed=await get_installed_mods(self.service, server),
                           available=await get_available_mods(interaction, self.service, server))
        await view.render()
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(embed=embed, view=view,
                                                ephemeral=utils.get_ephemeral(interaction))
        try:
            await view.wait()
        finally:
            await interaction.delete_original_response()

    @mods.command(name="install", description=_('Install mods'))
    @app_commands.guild_only()
    @utils.app_has_roles(['Admin'])
    @app_commands.autocomplete(mod=available_mods_autocomplete)
    @app_commands.autocomplete(version=available_versions_autocomplete)
    async def _install(self, interaction: discord.Interaction,
                       server: app_commands.Transform[Server, utils.ServerTransformer(status=[Status.SHUTDOWN])],
                       mod: str, version: str):
        ephemeral = utils.get_ephemeral(interaction)
        if server.status != Status.SHUTDOWN:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(
                _("Server {} needs to be shut down to install mods.").format(server.name), ephemeral=True)
            return
        if '/' not in mod:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(_("Mod {} not found!").format(mod), ephemeral=True)
            return
        _folder, package = mod.split('/')
        folder = Folder(_folder)
        # noinspection PyUnresolvedReferences
        await interaction.response.defer(ephemeral=ephemeral)
        reference = server if folder == Folder.SavedGames else server.node
        current = await self.service.get_installed_package(reference, folder, package)
        if current == version:
            await interaction.followup.send(
                _("Mod {mod}_v{version} is already installed!").format(mod=package, version=version), ephemeral=True)
            return
        if current:
            msg = await interaction.followup.send(
                _("Updating mod {mod} from {current_version} to {new_version}, please wait ...").format(
                    mod=package, current_version=current, new_version=version), ephemeral=ephemeral)
            if not await self.service.uninstall_package(server, folder, package, current):
                await msg.edit(content=_("Mod {mod}_v{version} could not be uninstalled!").format(
                    mod=package, version=version))
            elif not await self.service.install_package(server, folder, package, version):
                await msg.edit(content=_("Mod {mod}_v{version} could not be installed!").format(
                    mod=package, version=version))
            else:
                await msg.edit(content=_("Mod {mod} updated to version {version}.").format(
                    mod=package, version=version))
        else:
            msg = await interaction.followup.send(_("Installing mod {}, please wait ...").format(package),
                                                  ephemeral=ephemeral)
            if not await self.service.install_package(server, folder, package, version):
                await msg.edit(content=_("Installation of mod {} failed.").format(package))
            else:
                await msg.edit(content=_("Mod {mod} installed with version {version}.").format(
                    mod=package, version=version))

    @mods.command(description=_('Uninstall mods'))
    @app_commands.guild_only()
    @utils.app_has_roles(['Admin'])
    @app_commands.autocomplete(mod=installed_mods_autocomplete)
    async def uninstall(self, interaction: discord.Interaction,
                        server: app_commands.Transform[Server, utils.ServerTransformer(status=[Status.SHUTDOWN])],
                        mod: str, force: bool = False):
        ephemeral = utils.get_ephemeral(interaction)
        if server.status != Status.SHUTDOWN:
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(
                _("Server {} needs to be shut down to uninstall mods.").format(server.name), ephemeral=True)
            return
        folder, package, version = mod.split('/')
        # noinspection PyUnresolvedReferences
        await interaction.response.defer(ephemeral=ephemeral)
        msg = await interaction.followup.send(_("Uninstalling mod {}, please wait ...").format(package),
                                              ephemeral=ephemeral)
        if not await self.service.uninstall_package(server, Folder(folder), package, version, force):
            await msg.edit(content=_("Mod {mod}_v{version} could not be uninstalled!").format(mod=package,
                                                                                              version=version))
            return
        await msg.edit(content=_("Mod {} uninstalled.").format(package))

    @mods.command(name="list", description=_('List all installed mods'))
    @app_commands.guild_only()
    @utils.app_has_roles(['DCS Admin'])
    async def _list(self, interaction: discord.Interaction,
                    server: app_commands.Transform[Server, utils.ServerTransformer]):
        ephemeral = utils.get_ephemeral(interaction)
        installed: dict[Folder, list[tuple[str, str]]] = {}
        for folder in Folder:
            reference = server if folder == Folder.SavedGames else server.node
            installed[folder] = await self.service.get_installed_packages(reference, folder)
        if not len(installed[Folder.RootFolder]) and not len(installed[Folder.SavedGames]):
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(_("No mod installed on server {}.").format(server.name),
                                                    ephemeral=True)
            return
        embed = discord.Embed(color=discord.Color.blue())
        embed.description = _("The following mods are installed on server {}:").format(server.name)
        for folder in Folder:
            if installed[folder]:
                embed.add_field(name=_("Folder"), value=folder.value)
                embed.add_field(name=_("Mod"), value='\n'.join([x[0] for x in installed[folder]]))
                embed.add_field(name=_("Version"), value='\n'.join([x[1] for x in installed[folder]]))
        # noinspection PyUnresolvedReferences
        await interaction.response.send_message(embed=embed, ephemeral=ephemeral)

    @mods.command(description=_('Download a mod'))
    @app_commands.guild_only()
    @app_commands.check(utils.restricted_check)
    @utils.app_has_roles(['Admin'])
    @app_commands.describe(url=_("GitHub repo link or download URL"))
    @app_commands.autocomplete(version=repo_version_autocomplete)
    async def download(self, interaction: discord.Interaction, folder: Folder, url: str, version: str | None = None):
        ephemeral = utils.get_ephemeral(interaction)
        if not utils.is_valid_url(url):
            # noinspection PyUnresolvedReferences
            await interaction.response.send_message(_("{} is not a valid URL!").format(url), ephemeral=True)
            return
        # noinspection PyUnresolvedReferences
        await interaction.response.defer(ephemeral=ephemeral)
        if utils.is_github_repo(url) and not version:
            try:
                version = await self.service.get_latest_repo_version(url)
            except aiohttp.ClientResponseError as ex:
                await interaction.followup.send(
                    _("Can't connect to {url}: {message}").format(url=url, message=ex.message), ephemeral=True
                )
                return
        if version:
            package_name = self.service.extract_repo_name(url).split('/')[-1]
            msg = await interaction.followup.send(
                _("Downloading {mod}_v{version} from GitHub ...").format(mod=package_name, version=version),
                ephemeral=ephemeral)
            try:
                urls = await self.service.download_from_repo(url, folder, version=version)
                if urls:
                    idx = await utils.selection(
                        interaction,
                        title='Select a download',
                        options=[
                            SelectOption(label=os.path.basename(url), value=str(idx))
                            for idx, url in enumerate(urls)
                        ]
                    )
                    if not idx:
                        await interaction.followup.send(_("Aborted."))
                        return

                    # download the file
                    await self.service.download(urls[int(idx)], folder, version)
            except FileExistsError:
                if not await utils.yn_question(interaction, _("File exists. Do you want to overwrite it?"),
                                               ephemeral=ephemeral):
                    await msg.edit(content=_("Aborted."))
                    return
                await self.service.download_from_repo(url, folder, version=version, force=True)
            except aiohttp.ClientResponseError as ex:
                await msg.edit(content=_("Error {code}: {mod}_v{version} {message}").format(
                    code=ex.status, mod=package_name, version=version, message=ex.message))
                return
            await msg.edit(content=_("{file} downloaded. Use {command} to install it.").format(
                file=f"{package_name}_v{version}",
                command=(await utils.get_command(self.bot, group=self.mods.name, name=self._install.name)).mention
            ))
        else:
            filename = url.split('/')[-1]
            msg = await interaction.followup.send(_("Downloading {} ...").format(filename), ephemeral=ephemeral)
            try:
                await self.service.download(url, folder, version)
            except FileExistsError:
                if not await utils.yn_question(interaction, _("File exists. Do you want to overwrite it?"),
                                               ephemeral=ephemeral):
                    return
                await self.service.download(url, folder, version, force=True)
            await msg.edit(content=_("{file} downloaded. Use {command} to install it.").format(
                file=filename, command=(await utils.get_command(self.bot, group=self.mods.name,
                                                                name=self._install.name)).mention))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.attachments:
            return

        if not isinstance(message.author, discord.Member):
            member = await self.bot.get_member(message.author.id)
            if not member:
                return
            # this is quite a hack honestly, but it works
            message.author = member

        patterns = [r'^(?P<package>.+?)_v(?P<version>\d+(?:\.\d+)+)\.zip$']
        if not ServerUploadHandler.is_valid(message, patterns=patterns, roles=self.bot.roles['DCS Admin']):
            return
        try:
            server = await ServerUploadHandler.get_server(message)
            if not server:
                return

            ctx = await self.bot.get_context(message)
            folder = await utils.selection(
                ctx,
                title="Where do you want to upload the mod?",
                options=[
                    SelectOption(label="SavedGames", value="SavedGames"),
                    SelectOption(label="RootFolder", value="RootFolder"),
                ]
            )
            if not folder:
                await message.channel.send(_("Aborted."))
                return

            handler = ServerUploadHandler(server=server, message=message, patterns=patterns)
            config = self.service.get_config(server)
            base_dir = os.path.expandvars(config[folder])
            await handler.upload(base_dir)
        except Exception as ex:
            self.log.exception(ex)
        finally:
            await message.delete()


async def setup(bot: DCSServerBot):
    await bot.add_cog(ModManager(bot))
