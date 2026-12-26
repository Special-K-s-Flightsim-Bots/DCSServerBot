from __future__ import annotations

import asyncio
import io
import os
import zipfile
from pathlib import Path

from core import Extension, Status, UploadStatus, get_translation, utils
from typing import TYPE_CHECKING
from typing_extensions import override

if TYPE_CHECKING:
    from core import Server

_ = get_translation("foothold")

__all__ = [
    "Foothold",
    "MAP_ASSET_PREFIXES",
]

#: Foothold Config map stamp -> release asset name prefix.
MAP_ASSET_PREFIXES: dict[str, str] = {
    "Afghanistan": "Foothold_AF_",
    "Caucasus": "Foothold_CA_",
    "Germany Cold War": "Foothold_GCW_",
    "Iraq": "Foothold_IRAQ_",
    "Kola": "Foothold_Ko_",
    "Persian Gulf": "Foothold_PG_",
    "South Atlantic": "Foothold_SA_",
    "Sinai Extended": "Foothold_SI_extended_",
    "Sinai North": "Foothold_SI_North_",
    "Syria Extended": "Foothold_SY_",
    "Normandy WWII": "WWII_Normandy_Foothold_",
}
WW2_PREFIX = "WWII_Normandy_Foothold_"
FILES_MANIFEST = "foothold-files.json"
FILES_PAYLOAD_PREFIX = "Foothold-files-"


def _version_tuple(tag: str) -> tuple[int, ...]:
    text = str(tag).strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    parts = text.split(".")
    if not 2 <= len(parts) <= 4 or any(not part.isdigit() for part in parts):
        raise ValueError(f"Invalid Foothold release tag: {tag!r}")
    return tuple(int(part) for part in parts) + (0,) * (4 - len(parts))


def _same_release(left: str, right: str) -> bool:
    try:
        return _version_tuple(left) == _version_tuple(right)
    except ValueError:
        return left.strip().casefold() == right.strip().casefold()


def _dirname(path: str) -> str:
    text = str(path)
    index = max(text.rfind("/"), text.rfind("\\"))
    return text[:index] if index >= 0 else ""


def _basename(path: str) -> str:
    text = str(path)
    index = max(text.rfind("/"), text.rfind("\\"))
    return text[index + 1:] if index >= 0 else text


def _join(directory: str, name: str) -> str:
    if not directory:
        return name
    separator = "\\" if directory.rfind("\\") > directory.rfind("/") else "/"
    return directory.rstrip("/\\") + separator + name


def _write_new(target: str, data: bytes) -> UploadStatus:
    """Create *target* exclusively with *data*; remove a partial file when the write fails."""
    try:
        handle = open(target, "xb")
    except FileExistsError:
        return UploadStatus.FILE_EXISTS
    except OSError as error:
        raise ValueError(f"the mission could not be written: {error}") from error
    try:
        with handle:
            handle.write(data)
    except BaseException:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise
    return UploadStatus.OK


def _check_destination(target: Path) -> None:
    # A subsequent load with use_orig=True can restore a stale .orig over the new file.
    backup = target.parent / ".dcssb" / target.name
    if any(os.path.lexists(p) for p in (target, backup, str(backup) + ".orig")):
        raise ValueError("Destination or its bot backup already exists.")


def _update_source(primary: Path) -> Path:
    return Path(utils.get_orig_file(str(primary), create_file=False) or primary)


class _UnconfirmedRotation(RuntimeError):
    """A missing DCS reply must never cause deletion of a possibly selected mission."""


def _save_verified(primary: Path, source: Path, current: bytes, target: Path, data: bytes) -> os.stat_result:
    if _update_source(primary) != source or source.read_bytes() != current:
        raise ValueError("Mission changed while preparing the update.")
    _check_destination(target)
    if _write_new(str(target), data) != UploadStatus.OK or target.read_bytes() != data:
        raise ValueError("Could not verify the new mission file.")
    return target.stat()


def _discard_copy(target: Path, created: os.stat_result, data: bytes) -> None:
    # Only an unselected, untouched file exclusively created by this attempt is ours.
    if not target.is_file():
        return
    current = target.lstat()
    if (os.path.samestat(created, current) and created.st_mtime_ns == current.st_mtime_ns
            and target.read_bytes() == data):
        target.unlink()


def _prepare_config(config: Path, entry: str, plan):
    """Read on the owning node. Agent node.read_file would return a transfer ID."""
    from plugins.foothold import filesupdate, missionbatch, missions

    try:
        original = config.read_bytes()
    except FileNotFoundError:
        original = None
    saved = missions.TargetText(str(config), missions._decode_text(original or b""), original is not None,
                                revision=filesupdate.digest(original) if original is not None else None)
    return missionbatch.prepare_config(entry, [plan], saved)


def _commit_config(update) -> None:
    """Commit only after the rotation slot is confirmed, under the Manager's write lock."""
    from core.utils import configwrite
    from plugins.foothold import configdoc, configimport, filesupdate, missions

    saved = update.current
    config = Path(saved.path)

    if not saved.present:
        config.parent.mkdir(parents=True, exist_ok=True)
        if _write_new(str(config), update.text.encode("utf-8")) != UploadStatus.OK:
            raise ValueError("The instance Config appeared during the update.")
        return
    if filesupdate.digest(config.read_bytes()) != saved.revision:
        raise ValueError("The instance Config changed during the update.")
    if not update.changed:
        return
    markers = Path(str(config) + ".new.json")
    try:
        before = markers.read_bytes()
    except FileNotFoundError:
        before = None
    previous = missions.pending_items(before, saved.revision) if before else {}
    added = configimport.additions(configimport.read_config(saved.text), configdoc.parse(update.text))
    pending = missions.pending_update(saved, update.text, added, previous)
    if pending:
        configwrite._atomic_write(markers, pending)
    try:
        stat = config.stat()
        if filesupdate.digest(config.read_bytes()) != saved.revision:
            raise ValueError("The instance Config changed during the update.")
        configwrite._atomic_write(config, update.text, mode=stat.st_mode & 0o7777, owner=(stat.st_uid, stat.st_gid))
    except Exception:
        # Another writer may already have supplied new markers. Never undo that save.
        if pending and markers.exists() and markers.read_bytes() == pending.encode("utf-8"):
            if before is None:
                markers.unlink()
            else:
                configwrite._atomic_write(markers, before.decode("utf-8"))
        raise


class Foothold(Extension):

    CONFIG_DICT = {
        "enabled": {
            "type": bool,
            "label": "Enabled",
            "default": True,
            "required": False
        }
    }

    def __init__(self, server: Server, config: dict):
        super().__init__(server, config)
        self._warned: set[tuple[str, str]] = set()
        self._lock = asyncio.Lock()
        self._selecting: dict[Path, asyncio.Future[str]] = {}

    @override
    @property
    def hidden(self) -> bool:
        return True

    @override
    async def startup(self, *, quiet: bool = False) -> bool:
        return await super().startup(quiet=True)

    @override
    def shutdown(self, *, quiet: bool = False) -> bool:
        return super().shutdown(quiet=True)

    @override
    async def get_mission_file(self, filename: str) -> str:
        if not self.enabled:
            return filename
        # A queued load of the same source must not fall back to the old mission
        # just because the first load has now created the destination.
        key = Path(filename)
        if key in self._selecting:
            return await asyncio.shield(self._selecting[key])
        self._selecting[key] = asyncio.get_running_loop().create_future()
        selected = filename
        try:
            async with self._lock:
                selected = await self._update_mission(filename)
        except Exception as error:
            self._warn_once(("update", str(error)), filename,
                            f"Foothold: could not update mission {_basename(filename)}: {error}")
        finally:
            self._selecting.pop(key).set_result(selected)
        return selected

    def _warn_once(self, key: tuple[str, str], filename: str, message: str) -> str:
        if key not in self._warned:
            self._warned.add(key)
            self.log.warning(message)
        return filename

    @staticmethod
    def _modules():
        from plugins.foothold import filesupdate, missions, releases
        return missions, releases, filesupdate

    @staticmethod
    def _matches(parsed, tag: str, map_name: str, variant: str, missions) -> bool:
        if parsed is None:
            return False
        if not _same_release(parsed.release, tag):
            return False
        if parsed.map.strip() != map_name:
            return False
        return missions.config_variant(parsed.config_entry, parsed.map) == variant

    def _select_asset(self, latest, prefix: str, variant: str, map_name: str,
                      filename: str) -> object | None:
        matches = [asset for asset in latest.mission_assets
                   if asset.name.casefold().startswith(prefix.casefold())]
        if variant == "WW2":
            matches = [asset for asset in matches
                       if asset.name.casefold().startswith(WW2_PREFIX.casefold())]
        else:
            matches = [asset for asset in matches
                       if not asset.name.casefold().startswith(WW2_PREFIX.casefold())]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            self._warn_once(("asset", f"{map_name}/{variant}"), filename,
                            f"Foothold: no release mission asset matches {map_name} ({variant}).")
        else:
            self._warn_once(("ambiguous", f"{map_name}/{variant}"), filename,
                            f"Foothold: more than one release mission asset matches {map_name} ({variant}).")
        return None

    async def _existing(self, path: str, missions) -> tuple[str, object | None]:
        try:
            raw = await asyncio.to_thread(Path(path).read_bytes)
        except FileNotFoundError:
            return "absent", None
        except OSError:
            return "unreadable", None
        parsed = await asyncio.to_thread(missions.parse_mission_bytes, raw)
        return "present", parsed

    async def _update_mission(self, filename: str) -> str:
        # A preset can leave either spelling in rotation. Only the visible path names the new copy.
        primary = Path(utils.logical_mission_path(filename))
        source = await asyncio.to_thread(_update_source, primary)
        try:
            current = await asyncio.to_thread(source.read_bytes)
        except FileNotFoundError:
            if source != primary:
                raise
            return filename
        except OSError as error:
            raise ValueError(f"the selected mission could not be read: {error}") from error
        missions, releases, filesupdate = self._modules()
        parsed = await asyncio.to_thread(missions.parse_mission_bytes, current)
        if parsed is None or not parsed.release.strip():
            if source != primary and not zipfile.is_zipfile(io.BytesIO(current)):
                raise ValueError(f"Invalid original mission archive: {source.name}")
            return filename
        map_name = parsed.map.strip()
        if not map_name:
            return filename
        variant = missions.config_variant(parsed.config_entry, parsed.map)
        prefix = MAP_ASSET_PREFIXES.get(map_name)
        if prefix is None:
            return self._warn_once(("map", map_name), filename,
                                   f"Foothold: mission {_basename(filename)} uses unknown map {map_name!r}; skipping update.")
        try:
            installed_version = _version_tuple(parsed.release)
        except ValueError as error:
            return self._warn_once(("release", parsed.release), filename, f"Foothold: {error}")
        latest = await releases.latest()
        try:
            latest_version = _version_tuple(latest.tag)
        except ValueError as error:
            return self._warn_once(("tag", str(latest.tag)), filename, f"Foothold: {error}")
        if latest_version <= installed_version:
            return filename

        # A publisher manifest takes precedence even over an existing stock copy.
        # A failed check must never turn a customized mission into a full download.
        from plugins.foothold import missionbatch
        if any(name in latest.assets or name in latest.unverified_assets
               for name in (missionbatch.LAYOUT_MANIFEST, missionbatch.MANIFEST)):
            try:
                return await self._verified_copy(filename, primary, source, current, parsed, latest, variant)
            except _UnconfirmedRotation as error:
                message = (f"Foothold could not confirm the rotation for {_basename(filename)}. "
                           "Check the mission list and instance Config before retrying.")
                self.log.warning(f"{message} {error}")
                await self._audit(message)
                return filename
            except Exception as error:
                key = ("verified", f"{filename}:{latest.tag}")
                if key not in self._warned:
                    message = _("Foothold kept {mission}. No verified update to {release} could be applied. "
                                "Review the mission in the Foothold manager.").format(
                        mission=_basename(filename), release=latest.tag)
                    self._warn_once(key, filename, f"{message} {error}")
                    await self._audit(message)
                return filename

        asset = self._select_asset(latest, prefix, variant, map_name, filename)
        if asset is None:
            return filename

        canonical_name = asset.name[:-4] + ".miz" if asset.name.lower().endswith(".zip") else asset.name
        directory = _dirname(filename) if Path(filename) == primary else str(primary.parent)
        canonical_path = _join(directory, canonical_name)
        state, existing = await self._existing(canonical_path, missions)
        if state == "unreadable":
            return self._warn_once(("existing", canonical_name), filename,
                                   f"Foothold: existing release mission {canonical_name} could not be read; not overwriting.")
        if state == "present":
            if self._matches(existing, latest.tag, map_name, variant, missions):
                return await self._select(filename, canonical_path, canonical_name, latest.tag)
            return self._warn_once(("existing", canonical_name), filename,
                                   f"Foothold: {canonical_name} already exists for {_basename(filename)} "
                                   f"but is not {latest.tag}; not overwriting.")

        data, inner_name = await self._download(latest, asset, current, canonical_name,
                                                 releases, missions, filesupdate)

        parsed_new = await asyncio.to_thread(missions.parse_mission_bytes, data)
        if not self._matches(parsed_new, latest.tag, map_name, variant, missions):
            raise ValueError("the downloaded mission does not match the selected mission type and release")

        target_path = _join(directory, inner_name)
        if target_path != canonical_path:
            state, existing = await self._existing(target_path, missions)
            if state == "unreadable":
                return self._warn_once(("existing", inner_name), filename,
                                       f"Foothold: existing release mission {inner_name} could not be read; not overwriting.")
            if state == "present":
                if self._matches(existing, latest.tag, map_name, variant, missions):
                    return await self._select(filename, target_path, inner_name, latest.tag)
                return self._warn_once(("existing", inner_name), filename,
                                       f"Foothold: {inner_name} already exists for {_basename(filename)} "
                                       f"but is not {latest.tag}; not overwriting.")

        status = await asyncio.to_thread(_write_new, target_path, data)
        if status == UploadStatus.FILE_EXISTS:
            state, existing = await self._existing(target_path, missions)
            if state == "present" and self._matches(existing, latest.tag, map_name, variant, missions):
                return await self._select(filename, target_path, inner_name, latest.tag)
            return self._warn_once(("write", inner_name), filename,
                                   f"Foothold: {inner_name} already exists on the node; not overwriting.")
        if status != UploadStatus.OK:
            raise ValueError(f"the write did not complete: {status}")
        return await self._select(filename, target_path, inner_name, latest.tag)

    async def _verified_copy(self, filename: str, primary: Path, source: Path, current: bytes,
                             parsed, latest, variant: str) -> str:
        from plugins.foothold import missionbatch, missions

        if any(part.casefold() == ".dcssb" for part in primary.parts):
            raise ValueError("Select the original mission, not a bot working copy.")
        target = primary.with_name(missionbatch.destination(primary.name, parsed.release, latest.tag))
        await asyncio.to_thread(_check_destination, target)
        rules = await missionbatch.release_catalog(latest)
        rule = rules.get((parsed.release, parsed.map)) if rules else None
        if not rule or rule.target != self._select_asset(latest, MAP_ASSET_PREFIXES[parsed.map], variant,
                                                        parsed.map, str(primary)):
            raise ValueError("No verified update for this map and version.")
        if not missionbatch.matches_mission_version(parsed, rule):
            raise ValueError("Unverified mission version.")
        # Use the Manager's full plan. The copy must succeed without any approvals.
        plan = await missionbatch.download_plan(rule, manual=True)
        data = await asyncio.to_thread(missionbatch.build_copy, plan, current)
        updated = await asyncio.to_thread(missions.parse_mission_bytes, data)
        if not self._matches(updated, latest.tag, parsed.map, variant, missions):
            raise ValueError("The updated mission does not match the selected mission type and release.")
        config = Path(await missions.saves_path(self.server, missions.ConfigTarget(variant)))
        update = await asyncio.to_thread(_prepare_config, config, updated.config_entry, plan)
        created = await asyncio.to_thread(_save_verified, primary, source, current, target, data)
        try:
            return await self._select(filename, str(target), target.name, latest.tag, update=update)
        except _UnconfirmedRotation:
            raise
        except Exception as error:
            slots = await self.server.getMissionList()
            target_key = missions._logical_key(str(target))
            if any(missions._logical_key(item) == target_key for item in slots):
                raise _UnconfirmedRotation("The new copy is still in the rotation.") from error
            await asyncio.to_thread(_discard_copy, target, created, data)
            raise

    async def _download(self, latest, asset, current: bytes, canonical_name: str,
                        releases, missions, filesupdate) -> tuple[bytes, str]:
        manifest = latest.assets.get(FILES_MANIFEST)
        package = latest.assets.get(f"{FILES_PAYLOAD_PREFIX}{latest.tag}.zip")
        if manifest is not None and package is not None:
            raw_envelope = await releases.download(manifest, max_bytes=filesupdate.MAX_ENVELOPE_BYTES)
            envelope = await asyncio.to_thread(filesupdate.parse_envelope, raw_envelope, latest.tag)
            if (envelope.payload.name, envelope.payload.length, envelope.payload.digest) != (
                    package.name, package.size, package.digest):
                raise ValueError("the files-only manifest and release payload metadata disagree")
            match = await asyncio.to_thread(filesupdate.match_source, envelope, current)
            if match is not None:
                payload = await releases.download(package, max_bytes=filesupdate.MAX_PAYLOAD_BYTES)
                data = await asyncio.to_thread(filesupdate.build_copy, envelope, payload, current)
                return data, canonical_name
        raw = await releases.download(asset, max_bytes=filesupdate.MAX_MISSION_BYTES)
        inner_name, data = await asyncio.to_thread(
            missions.mission_from_release_zip, raw, latest.tag,
            max_bytes=filesupdate.MAX_MISSION_BYTES)
        return data, inner_name

    async def _replace_slot(self, index: int, path: str) -> None:
        live = getattr(self.server, "status", None) in (Status.RUNNING, Status.PAUSED, Status.STOPPED)
        try:
            result = await self.server.replaceMission(index + 1, path)
        except Exception as error:
            if not live:
                raise
            # A timed-out RPC may already have changed the live slot. getMissionList
            # alone would just read the old cache in that case.
            try:
                reply = await self.server.send_to_dcs_sync({"command": "listMissions"})
                result = [os.path.normpath(item) for item in reply["missionList"]]
                self.server.settings.set_cached("missionList", result)
                if "listStartIndex" in reply:
                    self.server.settings.set_cached("listStartIndex", reply["listStartIndex"])
            except Exception as read_error:
                raise _UnconfirmedRotation(f"Could not confirm rotation after {error}") from read_error
        if index >= len(result) or Path(result[index]) != Path(path):
            raise ValueError("The server did not switch the selected rotation slot.")

    async def _select(self, old_filename: str, new_path: str, new_name: str, release: str, *, update=None) -> str:
        from plugins.foothold import missions

        mission_list = list(await self.server.getMissionList())
        key = missions._logical_key(old_filename)
        slots = [i for i, item in enumerate(mission_list) if missions._logical_key(item) == key]
        if not slots and update is None and new_path in mission_list:
            return new_path
        if len(slots) != 1:
            raise ValueError("Could not identify a unique rotation slot for the selected mission.")
        index = slots[0]
        await self._replace_slot(index, new_path)
        if update is not None:
            try:
                async with missions.config_write_lock(self.server.node, update.current.path):
                    await asyncio.to_thread(_commit_config, update)
            except Exception:
                current = await self.server.getMissionList()
                if index < len(current) and Path(current[index]) == Path(new_path):
                    await self._replace_slot(index, mission_list[index])
                raise

        old_name = _basename(old_filename)
        message = f"Foothold updated mission {old_name} -> {new_name} ({release})."
        self.log.info(f"  => {message}")
        await self._audit(message)
        return new_path

    async def _audit(self, message: str) -> None:
        try:
            bot = self.bot
            if bot is not None:
                await bot.audit(message, server=self.server)
        except Exception:
            pass
