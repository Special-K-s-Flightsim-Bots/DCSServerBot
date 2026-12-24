"""A symbolic link or junction INSIDE a mod tree: the NAME is judged, the link is followed.

An archive entry name and an ``install.log`` line are content, not a caller's identity: the name has
to stay below the tree it is joined onto — no absolute name, no drive-qualified name, no ``..`` that
climbs above it. A link below the tree is a different matter: an archive cannot create one, so a
symbolic link or a Windows junction there was made by the operator (the usual way of sharing a
folder between instances), and following it is their decision. The write, the removal and the
restore therefore act on the RESOLVED path the link names, and a name that climbs out of the tree is
still refused whatever links sit in it.

Each pin is a RESULT: an inside name installs and uninstalls through the link, an escaping name
writes and removes nothing anywhere.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys

import pytest

from conftest import needs_symlinks, symlinks_available  # noqa: F401 - the skipif reads it here

try:
    from services.modmanager.service import Folder, ModManagerService, _resolved_below
except ImportError as ex:  # pragma: no cover - depends on the bot's deps being installed
    pytest.skip(f"the bot's core cannot be imported ({ex})", allow_module_level=True)

from test_modmanager_archive_containment import (  # noqa: E402
    LOG, _backup, _installation, _node, _package_root, _service, _warnings, _zip,
)
from test_modmanager_node_aware import Cursor  # noqa: E402


def _linked(installation, outside, name="link"):
    """``installation/Mods/<name>`` as a link to *outside*: the usual shared-folder setup."""
    link = installation / "Mods" / name
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(outside, target_is_directory=True)
    return link


# ------------------------------------------------- the decision: the name in, the link followed

@needs_symlinks
def test_a_link_out_of_the_tree_is_followed_and_a_climbing_name_is_not(tmp_path):
    """A link below the tree is the operator's own and is followed; a climbing name is not."""
    root = tmp_path / "dcs"
    (root / "Mods").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "Mods" / "link").symlink_to(outside, target_is_directory=True)

    assert _resolved_below(root, "Mods/link/entry.lua") == os.path.realpath(outside / "entry.lua")
    assert _resolved_below(root, "Mods/plain.txt") == str(root / "Mods" / "plain.txt")
    assert _resolved_below(root, "Mods/link/../../evil.txt") is None


@needs_symlinks
def test_a_link_pointing_inside_the_tree_answers_the_resolved_path(tmp_path):
    """A link that stays below the tree is accepted, and the value is the file it really names."""
    root = tmp_path / "dcs"
    (root / "Mods").mkdir(parents=True)
    real = root / "Mods" / "real"
    real.mkdir()
    (root / "Mods" / "link").symlink_to(real, target_is_directory=True)

    answer = _resolved_below(root, "Mods/link/x.lua")
    assert answer is not None
    assert answer == os.path.realpath(real / "x.lua"), answer
    assert f"{os.sep}Mods{os.sep}link{os.sep}" not in answer, (
        "the writer would follow the link instead of the checked route")


# --------------------------------------------- an install goes through the operator's shared folder

@pytest.mark.asyncio
@needs_symlinks
async def test_an_install_through_a_symlinked_folder_writes_to_the_shared_folder(tmp_path, caplog):
    """An entry below a link out of the installation lands in the shared folder, logged relatively."""
    root = _package_root(tmp_path)
    filename = _zip(root, {"Mods/x.lua": "return", "Mods/link/entry.lua": "shared"})
    installation = _installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _linked(installation, outside)
    cursor = Cursor()
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)}, cursor)

    with caplog.at_level(logging.WARNING, logger=LOG):
        installed = await service.do_install(_node(installation), Folder.RootFolder, "Test", "1.0",
                                             str(root), str(filename))

    assert installed is True, "a link below the tree does not refuse the archive"
    assert (outside / "entry.lua").read_text(encoding="utf-8") == "shared"
    assert (installation / "Mods" / "x.lua").exists()
    log_text = (root / ".node-local" / "Test_v1.0" / "install.log").read_text(encoding="utf-8")
    assert "w Mods/link/entry.lua" in log_text, "the log keeps the relative name, not the link target"
    assert cursor.statements, "the install is recorded"
    assert not _warnings(caplog), _warnings(caplog)


@pytest.mark.asyncio
@needs_symlinks
async def test_an_install_of_a_folder_package_through_a_symlinked_subfolder_writes_to_the_shared_folder(
        tmp_path):
    """The directory-package walk follows the link the same way."""
    root = _package_root(tmp_path)
    package = root / "Test_v1.0"
    (package / "Mods").mkdir(parents=True)
    (package / "Mods" / "x.lua").write_text("return", encoding="utf-8")
    (package / "Mods" / "link").mkdir()
    (package / "Mods" / "link" / "entry.lua").write_text("shared", encoding="utf-8")
    installation = _installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _linked(installation, outside)
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    installed = await service.do_install(_node(installation), Folder.RootFolder, "Test", "1.0",
                                         str(root), str(package))

    assert installed is True
    assert (outside / "entry.lua").read_text(encoding="utf-8") == "shared"
    assert (installation / "Mods" / "x.lua").exists()


@pytest.mark.asyncio
@needs_symlinks
async def test_a_climbing_entry_still_refuses_the_archive_when_a_link_is_present(tmp_path, caplog):
    """The lexical guard is unchanged: one climbing entry refuses the whole archive, link or not."""
    root = _package_root(tmp_path)
    filename = _zip(root, {"Mods/link/entry.lua": "shared", "../evil.txt": "pwned"})
    installation = _installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _linked(installation, outside)
    cursor = Cursor()
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)}, cursor)

    with caplog.at_level(logging.WARNING, logger=LOG):
        installed = await service.do_install(_node(installation), Folder.RootFolder, "Test", "1.0",
                                             str(root), str(filename))

    assert installed is False
    assert not (tmp_path / "evil.txt").exists()
    assert not (outside / "entry.lua").exists(), "nothing was written before the refusal"
    assert not (root / ".node-local" / "Test_v1.0").exists()
    assert not cursor.statements
    assert any("names a place outside" in message for message in _warnings(caplog))


# -------------------------------------------- a removal and a restore follow the same link

@pytest.mark.asyncio
@needs_symlinks
async def test_a_removal_through_a_symlinked_subfolder_removes_from_the_shared_folder(tmp_path):
    """A log line below a link out of the installation removes the file the install put there."""
    root = _package_root(tmp_path)
    installation = _installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "entry.lua"
    victim.write_text("installed through the link", encoding="utf-8")
    _linked(installation, outside)
    backup = _backup(root, "w Mods/link/entry.lua\n")
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    removed = await service.do_uninstall(_node(installation), Folder.RootFolder, "Test", "1.0",
                                         str(backup))

    assert removed is True
    assert not victim.exists(), "the file the install wrote through the link was not removed"


@pytest.mark.asyncio
@needs_symlinks
async def test_a_restore_through_a_symlinked_subfolder_writes_to_the_shared_folder(tmp_path):
    """An ``x`` line below a link out of the installation restores the backup through the link."""
    root = _package_root(tmp_path)
    installation = _installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "entry.lua"
    victim.write_text("modified", encoding="utf-8")
    _linked(installation, outside)
    backup = _backup(root, "x Mods/link/entry.lua\n")
    (backup / "Mods").mkdir()
    (backup / "Mods" / "link").mkdir()
    (backup / "Mods" / "link" / "entry.lua").write_text("original", encoding="utf-8")
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    removed = await service.do_uninstall(_node(installation), Folder.RootFolder, "Test", "1.0",
                                         str(backup))

    assert removed is True
    assert victim.read_text(encoding="utf-8") == "original", "the backup was not restored"


@pytest.mark.asyncio
@needs_symlinks
async def test_a_log_line_that_climbs_out_is_still_skipped(tmp_path, caplog):
    """A log name that leaves the tree is skipped even when a link sits in it: the lexical guard."""
    root = _package_root(tmp_path)
    installation = _installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _linked(installation, outside)
    victim = tmp_path / "victim.txt"
    victim.write_text("survives", encoding="utf-8")
    backup = _backup(root, "w Mods/link/../../victim.txt\n")
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    with caplog.at_level(logging.WARNING, logger=LOG):
        removed = await service.do_uninstall(_node(installation), Folder.RootFolder, "Test", "1.0",
                                             str(backup))

    assert removed is True
    assert victim.read_text(encoding="utf-8") == "survives"
    assert any("Mods/link/../../victim.txt" in message for message in _warnings(caplog))


# ------------------------------------------ an uninstall never removes a link or the folder it shares

@pytest.mark.asyncio
@needs_symlinks
async def test_an_uninstall_does_not_remove_a_linked_directory(tmp_path):
    """A ``w`` line naming the link itself leaves the link and the folder it points at alone."""
    root = _package_root(tmp_path)
    installation = _installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = _linked(installation, outside)
    backup = _backup(root, "w Mods/link\n")
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    removed = await service.do_uninstall(_node(installation), Folder.RootFolder, "Test", "1.0",
                                         str(backup))

    assert removed is True
    assert link.is_symlink(), "the operator's link was removed"
    assert outside.is_dir(), "the shared folder the link points at was removed"


@pytest.mark.asyncio
@needs_symlinks
async def test_an_uninstall_leaves_a_shared_folder_that_was_there_before_the_install(tmp_path):
    """The customer's shape: a pre-existing folder inside the shared folder survives the uninstall."""
    root = _package_root(tmp_path)
    installation = _installation(tmp_path)
    shared = tmp_path / "shared_scripts"
    (shared / "Hooks").mkdir(parents=True)
    link = installation / "Mods" / "link"
    link.symlink_to(shared, target_is_directory=True)
    filename = _zip(root, {"Mods/link/Hooks/OlympusHook.lua": "-- hook"})
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    assert await service.do_install(_node(installation), Folder.RootFolder, "Test", "1.0",
                                    str(root), str(filename)) is True
    backup = root / ".node-local" / "Test_v1.0"
    log_text = (backup / "install.log").read_text(encoding="utf-8")
    assert "w Mods/link/Hooks\n" not in log_text, f"a folder that already existed was logged: {log_text}"

    assert await service.do_uninstall(_node(installation), Folder.RootFolder, "Test", "1.0",
                                      str(backup)) is True
    assert (shared / "Hooks").is_dir(), "the shared folder was removed by the uninstall"
    assert not (shared / "Hooks" / "OlympusHook.lua").exists(), "the installed file was not removed"
    assert link.is_symlink()


@pytest.mark.asyncio
async def test_an_uninstall_prune_stops_at_the_installation(tmp_path):
    """The directory prune removes the install's empty folders and nothing above the target."""
    parent = tmp_path / "parent"
    installation = parent / "dcs"
    (installation / "Mods" / "sub").mkdir(parents=True)
    root = _package_root(tmp_path)
    backup = _backup(root, "w Mods/sub\n")
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    assert await service.do_uninstall(_node(installation), Folder.RootFolder, "Test", "1.0",
                                      str(backup)) is True

    assert not (installation / "Mods" / "sub").exists()
    assert not (installation / "Mods").exists(), "the now-empty parent inside the installation stayed"
    assert installation.is_dir(), "the prune climbed to the installation itself"
    assert parent.is_dir(), "the prune climbed above the installation"


# --------------------------------------------------- a path genuinely inside is still installed

@pytest.mark.asyncio
@needs_symlinks
async def test_a_link_that_stays_inside_the_tree_still_installs_and_uninstalls(tmp_path):
    """The positive control: nothing about a legitimately inside route changed."""
    root = _package_root(tmp_path)
    filename = _zip(root, {"Mods/real/entry.lua": "return"})
    installation = _installation(tmp_path)
    (installation / "Mods" / "real").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    # a link that points INTO the installation: the route is inside on the resolved pair
    (installation / "Mods" / "link").symlink_to(installation / "Mods" / "real", target_is_directory=True)
    backup = root / ".node-local" / "Test_v1.0"
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    assert await service.do_install(_node(installation), Folder.RootFolder, "Test", "1.0",
                                    str(root), str(filename)) is True
    assert (installation / "Mods" / "real" / "entry.lua").read_text(encoding="utf-8") == "return"
    assert (backup / "install.log").read_text(encoding="utf-8") == "w Mods/real/entry.lua\n", (
        "the folder was already there, so the install did not log it")

    assert await service.do_uninstall(_node(installation), Folder.RootFolder, "Test", "1.0",
                                      str(backup)) is True
    assert not (installation / "Mods" / "real" / "entry.lua").exists()
    assert (installation / "Mods" / "real").is_dir(), "the pre-existing folder was removed"


# ------------------------------------------------------- the Windows junction (the shared folder)

@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="a junction exists only on Windows")
async def test_an_install_through_a_junction_writes_to_the_shared_folder(tmp_path):
    """The customer's setup: ``Mods\\link`` is a junction to another folder; the install goes through."""
    root = _package_root(tmp_path)
    filename = _zip(root, {"Mods/link/entry.lua": "shared"})
    installation = _installation(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = installation / "Mods" / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                   check=True, capture_output=True)
    service = _service({"RootFolder": str(root), "SavedGames": str(tmp_path)})

    installed = await service.do_install(_node(installation), Folder.RootFolder, "Test", "1.0",
                                         str(root), str(filename))

    assert installed is True
    assert (outside / "entry.lua").read_text(encoding="utf-8") == "shared"

    backup = root / ".node-local" / "Test_v1.0"
    assert await service.do_uninstall(_node(installation), Folder.RootFolder, "Test", "1.0",
                                      str(backup)) is True
    assert link.is_dir() and link.resolve() == outside.resolve(), "the junction was removed by the uninstall"
    assert outside.is_dir(), "the folder the junction points at was removed"
