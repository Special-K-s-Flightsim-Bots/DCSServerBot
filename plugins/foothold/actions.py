"""Remove a verified Foothold file that has no rotation index."""
from __future__ import annotations

import glob
from hashlib import sha256

from core.action_results import ActionResult
from core.actions import action

from . import missions


def removable_file(item: missions.MissionInfo) -> bool:
    # Node.remove_file accepts glob patterns. A destructive request must name one literal file.
    parts = item.relative_path.replace("\\", "/").split("/")
    return (not item.active and item.name.lower().endswith(".miz")
            and glob.escape(item.path) == item.path
            and all(part.casefold() not in ("", ".", "..", ".dcssb") and ":" not in part for part in parts))


async def mission_revision(server, item: missions.MissionInfo) -> str:
    """Bind the confirmation to the actual primary, independent of the picker metadata cache."""
    if not removable_file(item):
        return ""
    data = await server.node.read_file(item.path)
    if not isinstance(data, bytes) or missions.parse_mission_bytes(data) is None:
        return ""
    return sha256(data).hexdigest()


@action
async def delete_foothold_file(ctx, server_name: str, name: str, revision: str) -> ActionResult:
    """A disk-only removal cannot use delete_missions, which requires a rotation index."""
    from plugins.mission import actions as mission_actions

    server = ctx.resolve_server(server_name)
    refused = ActionResult(success=False, message="Mission changed or in use. Refresh the mission list.")
    if server is None or not revision:
        return refused
    # Resolve an exact name from the server's own Foothold listing. Never use a posted filesystem path.
    items = await missions.list_foothold_missions(server)
    item = missions.find_mission(items, name)
    if not item or item.relative_path != name or await mission_revision(server, item) != revision:
        return refused
    keys = {missions._logical_key(item.path), missions._logical_key(name)}
    rotation = await server.getMissionList()
    current = await mission_actions._running_mission_file(server)
    if (server.status in mission_actions.MISSION_DELETE_REFUSED_STATES
            or (current and missions._logical_key(current) in keys)
            or any(missions._logical_key(path) in keys for path in rotation)):
        return refused
    try:
        await mission_actions._delete_mission_files(server, item.path)
    except OSError:
        return ActionResult(success=False, message=f"Could not delete all files for {name}. Check the Missions folder.")
    return ActionResult(success=True, message=f"Deleted {name} from disk.")
