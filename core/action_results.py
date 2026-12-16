"""
Action result dataclasses — shared return types for all transports.

Each action returns a dataclass with a consistent interface:
  - success: bool
  - message: str  (human-readable, safe to show in any UI)
  - data: dict    (structured data for programmatic consumers)

Transports wrap these into their response format:
  - Discord: interaction.followup.send(result.message)
  - REST:    {"status": "ok"/"error", "message": ..., **result.data}
  - MCP:     {"status": "ok"/"error", "message": ..., **result.data}
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TypedDict


@dataclass
class ActionResult:
    """Base result for all actions.

    ``code`` is the MACHINE-readable outcome, empty for the action's own answer (a success, or a
    domain refusal): a transport maps it to a status instead of parsing ``message``. It is a FIELD
    and deliberately not part of :meth:`to_dict` — the console and the Discord renderer consume that
    envelope and must not gain a key.
    """
    success: bool
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "ok" if self.success else "error",
            "message": self.message,
            **self.data,
        }


#: The outcome codes :attr:`ActionResult.code` carries. Each names a refusal the ACTION SEAM made —
#: never the action's own answer, which stays ``""``. The status a transport maps them to is that
#: transport's business; these strings are the wire contract.

#: the action is not registered in this installation (its plugin is not loaded)
ACTION_UNAVAILABLE = "action_unavailable"
#: the in-flight guard refused a second call against the same target
TARGET_BUSY = "target_busy"
#: the action raised — a bug, not a refusal
ACTION_FAILED = "action_failed"
#: the thing the action names does not exist — a file, a player, a recording
NOT_FOUND = "not_found"


@dataclass
class ServerControlResult(ActionResult):
    """Result for server start/stop/restart operations."""
    server_name: str = ""


@dataclass
class MissionControlResult(ActionResult):
    """Result for mission pause/unpause/restart/rotate operations."""
    server_name: str = ""


@dataclass
class MissionLoadResult(ActionResult):
    """Result for mission load operation."""
    server_name: str = ""
    mission_name: str = ""


class MissionEntry(TypedDict, total=False):
    """One entry of :attr:`MissionListResult.missions` — the keys the actions write, and only those.

    Every key is optional because the list carries three shapes: a scanned file
    (``name``/``path``/``installed``), a configured rotation row
    (``index``/``name``/``path``/``copy``/``current``/``active``/``resolved``) and the add picker's
    file (``name``/``path``). Declaring them is what keeps a future field — a player-carrying one in
    particular — from being added to a READ payload without stating it here.
    """
    index: int
    name: str
    path: str
    installed: bool
    copy: str
    current: bool
    active: bool
    resolved: bool


@dataclass
class MissionListResult(ActionResult):
    """Result for mission list queries.

    ``missions`` is a typed entry list; the configured-mission reads that answer the server's own
    ``missionList`` also put a plain path string per entry, which is why a ``str`` is admitted.
    """
    server_name: str = ""
    missions: list[MissionEntry | str] = field(default_factory=list)


@dataclass
class MissionUploadResult(ActionResult):
    """Result for a mission UPLOAD (the ``upload_mission`` action).

    Carries the bot's own typed outcome through untouched (``upload_status`` is the
    :class:`core.data.node.UploadStatus` NAME — ``OK`` / ``FILE_EXISTS`` / ``FILE_IN_USE`` /
    ``READ_ERROR`` / ``WRITE_ERROR``), so a transport reports what the ONE writer reported instead
    of inventing its own success rule.

    * ``mission_name`` — the logical name (``.orig`` / ``.dcssb`` stripped), what a caller shows.
    * ``filename`` — the validated destination filename inside ``missions_dir`` (a leaf), so a caller
      that wants to load it right after does not rebuild the path itself.
    """
    server_name: str = ""
    mission_name: str = ""
    filename: str = ""
    upload_status: str = ""


@dataclass
class MissionDownloadResult(ActionResult):
    """Result for a mission DOWNLOAD (the ``download_mission`` action).

    The BYTES ride this result (``content``) together with the LOGICAL filename to stream
    (``filename``, ``.orig`` / ``.dcssb`` stripped) — the resolution and the path validation both
    happen inside the action, so every caller streams the same bytes under the same name and none
    of them re-resolves the newest copy.

    ``content`` is a FIELD and not part of ``data``, so :meth:`ActionResult.to_dict` stays
    JSON-serialisable for a transport that only wants the outcome.
    """
    server_name: str = ""
    mission_name: str = ""
    filename: str = ""
    content: bytes = b""


@dataclass
class ServerInfoResult(ActionResult):
    """Result for server info queries."""
    server_name: str = ""
    status: str = ""
    mission_name: str = ""
    players_online: int = 0


@dataclass
class PlayerActionResult(ActionResult):
    """Result for player ban/unban operations."""
    player_name: str = ""
    ucid: str = ""


@dataclass
class PlayerScreenshotResult(PlayerActionResult):
    """Result for a player screenshot capture.

    ``screenshot`` is the KEY the server wrote the image under, relative to its own web GUI root
    (``/screenshots/<name>.png``, or the bare name before DCS 2.9.11) — never the image itself: the
    bytes belong to whichever transport wants them, so a caller that needs them reads that key
    through its own node access. A refusal (the server may not screenshot, the player is gone, the
    capture never appeared) leaves it empty and carries its typed reason in ``message``.
    """
    screenshot: str = ""


@dataclass
class NodeControlResult(ActionResult):
    """Result for node lifecycle operations (restart / shutdown / upgrade).

    Carries the node the operation was about, which every transport names back; a field stops it
    drifting from the message it was built with.
    """
    node_name: str = ""


@dataclass
class ServerConfigResult(ActionResult):
    """Result for a per-server CONFIGURATION operation (the DCS face).

    * ``refused`` — a WHOLE-ACTION typed reason, set only when the action did nothing at all (the
      caller is not an Admin, the name is unknown, or the server is up). When it is set,
      ``applied``/``skipped`` are empty.
    * ``applied`` — ``{key: {"from": …, "to": …}}`` for every key that WAS written, so a caller can
      offer a revert. A SECRET key's two sides are the redacted sentinels, never the value.
    * ``skipped`` — ``{key: reason}`` for the keys that could not be written.
    * ``ok`` — alias for the base :attr:`success` flag.

    Never carries a secret VALUE: the audit line and the message name the KEYS.
    """
    server_name: str = ""
    refused: str | None = None
    applied: dict[str, Any] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """Alias for :attr:`success`."""
        return self.success

    def to_dict(self) -> dict[str, Any]:
        """The base transport shape plus the config fields, so REST/MCP callers see the outcome."""
        out = super().to_dict()
        out.setdefault("server_name", self.server_name)
        out.setdefault("refused", self.refused)
        out.setdefault("applied", self.applied)
        out.setdefault("skipped", self.skipped)
        return out
