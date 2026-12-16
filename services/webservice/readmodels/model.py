"""Plain view records for the read-only dashboard.

Pure data: no I/O, no ``core`` import in THIS module, no HTTP, no Discord call — the records are
plain frozen dataclasses, so they can be built and asserted on without the bot's runtime
dependencies. Every figure a template renders is an attribute of one of these records, so "every
number comes from a named source" is a property of the types rather than a promise in a comment.

THE STATUS VOCABULARY is the mockups' one — RUNNING / PAUSED / STOPPED / SHUTDOWN as a coloured
dot plus a word (:data:`STATUS_WORDS`). Two deliberate additions, both documented rather than
silent, because a status page that lies is worse than one that has five words:

* ``Shutting down`` and ``Unregistered`` are not a live server state a reader acts on, so they
  fold into SHUTDOWN (a dead/red dot);
* ``Loading`` gets its own word with the amber dot instead of being reported as RUNNING — a
  server that is still loading is not a server players can join.

A value nobody mapped renders ``UNKNOWN`` with the stopped dot. Never blank, never an exception:
an empty string reaches the template as a missing dot and a reader who cannot tell "off" from
"the read model broke".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

__all__ = [
    "STATUS_WORDS", "DEFAULT_STATUS", "RAW_LABELS",
    "raw_status", "status_view", "StatusView",
    "SourceStatus", "NodeView", "DcsView", "DriveView", "InstanceView", "ServerView", "PlayerView",
    "WeatherView", "LOW_FREE_SHARE", "NO_STORAGE_SHARE", "format_size",
    "LaunchedPresetView",
    "ExtensionView", "LimitView", "ValuePart", "value_parts",
    "LogLine", "LogTail", "Overview",
    "NO_LIVE_REASON", "NO_SERVERS_MESSAGE", "NO_PLAYERS_MESSAGE", "NO_NODES_MESSAGE",
    "NO_INSTANCES_MESSAGE", "NO_NODE_INSTANCES_MESSAGE", "LOG_MISSING_MESSAGE",
    "LOG_EMPTY_MESSAGE", "LOG_LEVEL_EMPTY_MESSAGE", "SCOPED_EMPTY_MESSAGE",
    "NO_MISSION_MESSAGE", "NO_WEATHER_MESSAGE", "NOT_RUNNING_MESSAGE",
    "DCS_CHIP_CURRENT", "DCS_CHIP_UPDATE", "DCS_CHIP_UNCHECKED", "DCS_CHIP_ABSENT", "dcs_chip",
]


def _(message: str) -> str:
    """Mark a string as translatable for the extractor; return it UNCHANGED.

    See :func:`services.webservice.i18n._` — Babel reads the literal out of this module while the
    runtime call is an identity, so the record stays pure; the translation happens where the string
    is RENDERED (``{{ _(row.status.word) }}`` in the per-language template environment).
    """
    return message


#: raw ``Status`` value (lower-cased) -> (word, dot class). The dot classes are the shell
#: stylesheet's: run / pause / stop / dead. The word is marked translatable here (the row renders it
#: through the per-language environment), while the raw key stays the source vocabulary.
STATUS_WORDS: dict[str, tuple[str, str]] = {
    "running": (_("RUNNING"), "run"),
    "paused": (_("PAUSED"), "pause"),
    "stopped": (_("STOPPED"), "stop"),
    "shutdown": (_("SHUTDOWN"), "dead"),
    "shutting down": (_("SHUTDOWN"), "dead"),
    "unregistered": (_("SHUTDOWN"), "dead"),
    "loading": (_("LOADING"), "pause"),
}

#: what an unmapped status renders as (see the module docstring)
DEFAULT_STATUS: tuple[str, str] = (_("UNKNOWN"), "stop")

#: the transient states, listed so a reader can see which ones folded and which did not
RAW_LABELS: tuple[str, ...] = tuple(STATUS_WORDS)

# --------------------------------------------------------------------------- empty-state copy
# One sentence per empty state, defined HERE (next to the records, not in a template) so a test
# can assert the copy the page renders and a translation would have one owner.

NO_LIVE_REASON = _("Live state is not available yet. The bot is still starting up.")
NO_SERVERS_MESSAGE = _("No servers are registered on this cluster.")
#: the SCOPE-specific empty state (spec §10.6). A hoster whose ``managed_by`` matches no server, or
#: whose scope could not be resolved, gets THIS instead of the two sentences above: "no servers are
#: registered on this cluster" would be false (and would disclose cluster-wide state), and "live
#: state is not available yet" would read as a broken console. It is section-neutral on purpose —
#: every table is empty for the same reason, and it names the one action that fixes it.
SCOPED_EMPTY_MESSAGE = _("This view shows only the servers your roles manage, and none of them are "
                         "here. An administrator can add your role to a server's managed_by if you "
                         "should be seeing one.")
NO_PLAYERS_MESSAGE = _("No players are online right now.")
NO_NODES_MESSAGE = _("No nodes are registered.")
NO_INSTANCES_MESSAGE = _("No instances are configured.")
NO_NODE_INSTANCES_MESSAGE = _("No instances on this node.")
LOG_MISSING_MESSAGE = _("The bot log file is not available yet.")
LOG_EMPTY_MESSAGE = _("The bot log file is empty.")
#: the file has lines, but none at the level the panel is filtered to — never an empty frame
LOG_LEVEL_EMPTY_MESSAGE = _("No log lines match the selected level.")

# --- the SERVER OVERVIEW page's honest empty states (one sentence per state, as above). They say
# what is MISSING on a server card, never a blank cell a reader could mistake for a broken render.
#: no mission is loaded on the server (a STOPPED/SHUTDOWN server, or one between missions)
NO_MISSION_MESSAGE = _("No mission is loaded.")
#: the server is up but the bot reports no weather for it (a mission without a weather block, or a
#: server that has not reported one yet) — the weather half of a card, never its whole
NO_WEATHER_MESSAGE = _("No weather is reported.")
#: the card's one-line substitute for the whole mission/weather/runtime block when the server is not
#: up: those facts do not exist for a server that is not running, and zeroes would read as figures
NOT_RUNNING_MESSAGE = _("This server is not running.")

# --- the node row's DCS chip: one label per state (see :func:`dcs_chip`). The version, branch and
# latest build are OPERATOR DATA, so the msgids carry placeholders and the values are interpolated
# at render (the row's other sentence records work the same way).
#: checked, and the installed build is the newest on its branch
DCS_CHIP_CURRENT = _("DCS {version} @ {branch}")
#: checked, and a newer build exists on the installed branch (the chip wears the amber styling)
DCS_CHIP_UPDATE = _("DCS {version} → {latest}")
#: the cache holds no answer for this node (never checked, the last check failed, or the node is
#: offline). The literal is ``services.webservice.upgrade.NOTE_NO_CHECK``'s — one wording, one msgid.
DCS_CHIP_UNCHECKED = _("no update check yet")
#: the node declares no ``DCS:`` block at all — stated plainly, with no version and no claim
DCS_CHIP_ABSENT = _("no DCS on this node")


# --------------------------------------------------------------------------------- status


@dataclass(frozen=True, slots=True)
class StatusView:
    """One status: the word the page shows, its dot class, and the raw value it came from."""
    word: str
    dot: str
    raw: str


def raw_status(value) -> str:
    """The unwrapped status value as text: an enum becomes its ``.value``, anything else ``str``."""
    if value is None:
        return ""
    raw = getattr(value, "value", value)
    return str(raw)


def status_view(value) -> StatusView:
    """Map any status value onto the shell's vocabulary (never raises, never blank)."""
    raw = raw_status(value)
    word, dot = STATUS_WORDS.get(raw.strip().lower(), DEFAULT_STATUS)
    return StatusView(word=word, dot=dot, raw=raw)


# ---------------------------------------------------------------------------- source status


@dataclass(frozen=True, slots=True)
class SourceStatus:
    """Whether the read models had live state to read, and how to say so when they did not.

    ``live`` is False for every ``bot is None`` / early-start / import-unavailable case; the page
    then renders :data:`NO_LIVE_REASON` plus each section's own empty message, instead of a
    traceback or a zero that looks like a measurement.
    """
    live: bool
    reason: str = ""
    node_name: str | None = None
    master: bool = False


# ----------------------------------------------------------------------------------- views

@dataclass(frozen=True, slots=True)
class DcsView:
    """One node's DCS installation, as the CACHED poll answer knows it.

    The presence of this record IS the answer to "this node runs DCS" (``NodeView.dcs is None`` when
    it does not). Every fact inside it comes from the background poll
    (``services/webservice/dcs_update.py``) — never from a node call made while rendering.

    ``available`` is three-valued: ``True`` a newer build exists, ``False`` the node is current,
    ``None`` UNKNOWN (never checked, or the last check failed) — so a row can tell "up to date" from
    "not checked". A node that declares a DCS installation but has never been checked, and an offline
    node, both carry this record with empty strings and ``available is None``: the configuration says
    the installation exists, and no version is invented for it.
    """
    #: the installed branch, e.g. ``"release"``, or ``''`` while unknown
    branch: str = ""
    #: the installed version, e.g. ``"2.9.8.110"``, or ``''`` while unknown
    version: str = ""
    #: the newest version on the installed branch (the installed one when the node is current), or ``''``
    latest: str = ""
    #: three-valued availability — see the class docstring
    available: bool | None = None
    #: when the cached answer was produced (aware UTC), or ``None`` while nothing was checked
    checked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class NodeView:
    name: str
    master: bool
    online: bool
    instances: int
    servers: int
    players: int
    #: the node's DCS installation (:class:`DcsView`), or ``None`` when the node DECLARES none
    dcs: DcsView | None = None
    #: every FIXED drive of the node (:class:`DriveView`), TIGHTEST FIRST — the console's cached
    #: poll answer, or ``None`` when the cache holds nothing for this node (offline, never measured,
    #: or the last pass could not read it). ``None`` renders a dash: no figure at all, never a zero.
    storage: tuple[DriveView, ...] | None = None

    @property
    def dcs_chip(self) -> dict:
        """The DCS chip this row renders beside its name (see :func:`dcs_chip`)."""
        return dcs_chip(self.dcs)

    @property
    def storage_share(self) -> float:
        """The tightest drive's free SHARE (``0..1``), or :data:`NO_STORAGE_SHARE` for no answer.

        The value the Storage column sorts by, so "the tightest node first" is a property of the row
        rather than a rule the template would have to recompute. The sentinel is ABOVE every real
        share (a fraction never exceeds 1), which is what makes a node with no cached entry sort
        last ascending and first descending — the honest place for a row that states a dash.
        """
        shares = [drive.free_share for drive in self.storage or () if drive.total > 0]
        return min(shares) if shares else NO_STORAGE_SHARE


@dataclass(frozen=True, slots=True)
class DriveView:
    """One FIXED drive of a node, as the console's background poll last measured it.

    Every fact here comes from the poll (``services/webservice/storage.py``) — a node is never asked
    while a page renders, exactly as with :class:`DcsView`. The three figures are the node's own
    bytes, so a cell can print the free room, colour the tight drives and sort by the tightest one
    without a second measurement.
    """

    #: the short label a person reads: ``"D:"`` on Windows, a mount point (``"/"``) elsewhere
    drive: str = ""
    #: the drive's size in bytes — never 0 here; a mount of unknown size is not in the list
    total: int = 0
    #: the room left in bytes, clamped to ``0..total``
    free: int = 0

    @property
    def free_share(self) -> float:
        """The free room as a SHARE of the drive (``0..1``) — the column's sort key and the pill."""
        return 0.0 if self.total <= 0 else max(0.0, min(1.0, self.free / self.total))

    @property
    def warn(self) -> bool:
        """Whether this drive is BELOW :data:`LOW_FREE_SHARE` free — the cell then wears the pill."""
        return self.total > 0 and self.free_share < LOW_FREE_SHARE

    @property
    def free_label(self) -> str:
        """The free room as the cell prints it: ``96.4 GB``, ``212 GB``, ``812 KB``."""
        return format_size(self.free)


#: THE WARN THRESHOLD, stated once: a drive under a tenth free wears the cell's warn pill. It is the
#: monitoring service's own default and is READ NOWHERE ELSE — no per-node override is consulted
#: here, because a console cell is not an alert and must not disagree with the row's own figures
#: about what "tight" means.
LOW_FREE_SHARE = 0.10

#: The sentinel :attr:`NodeView.storage_share` answers when a node has NO cached drive list. Above
#: every real share, so such a row sorts last (ascending) among the rows that DO state a figure.
NO_STORAGE_SHARE = 2.0

#: The byte units a drive figure is printed in, largest first: (suffix, size).
_SIZE_UNITS: tuple[tuple[str, int], ...] = (
    ("TB", 1024 ** 4), ("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024))


def format_size(size) -> str:
    """A byte count as a reader says it: ``96.4 GB``, ``212 GB``, ``812 KB``, ``0 B``.

    One decimal below 100 of a unit and none at or above it, so a column of drive figures keeps the
    same width whether a drive holds terabytes or megabytes. Never blank, never negative: anything
    that is not a positive number prints ``0 B`` — the honest figure for a drive with no room left.
    """
    try:
        value = float(size)
    except (TypeError, ValueError):
        return "0 B"
    if value <= 0:
        return "0 B"
    for unit, scale in _SIZE_UNITS:
        if value >= scale:
            number = value / scale
            return f"{number:.1f} {unit}" if number < 100 else f"{number:.0f} {unit}"
    return f"{int(value)} B"


def dcs_chip(dcs: DcsView | None) -> dict:
    """The node row's ONE DCS label, as a ``say`` sentence record plus its styling flag.

    Four states and no others:

    * ``DCS {version} → {latest}`` with ``warn`` (``available is True``);
    * ``DCS {version} @ {branch}`` (``available is False``);
    * ``no update check yet`` (``available is None`` — never checked, the last check failed, or the
      node is offline, whose record carries no version by construction);
    * ``no DCS on this node`` (``dcs is None`` — the node declares no ``DCS:`` block).

    The two checked states require a version: a cache answer without one is UNKNOWN, never a claim
    of "up to date" with a blank figure.
    """
    if dcs is None:
        return {"msgid": DCS_CHIP_ABSENT, "params": {}, "warn": False}
    if dcs.available is True and dcs.version and dcs.latest:
        return {"msgid": DCS_CHIP_UPDATE, "params": {"version": dcs.version, "latest": dcs.latest},
                "warn": True}
    if dcs.available is False and dcs.version:
        return {"msgid": DCS_CHIP_CURRENT, "params": {"version": dcs.version, "branch": dcs.branch},
                "warn": False}
    return {"msgid": DCS_CHIP_UNCHECKED, "params": {}, "warn": False}


@dataclass(frozen=True, slots=True)
class InstanceView:
    name: str
    node_name: str
    server_name: str | None
    dcs_port: int | None
    webgui_port: int | None
    #: the link to the bound server's own page (``/fleet/<encoded-name>``), built by
    #: :func:`~.servers.server_url`. Empty when the instance is bound to no server — the name then
    #: renders as plain text.
    link: str = ""


@dataclass(frozen=True, slots=True)
class WeatherView:
    """One server's weather, in the same three facts the bot's status embed shows.

    THE FIELD SELECTION MIRRORS ``plugins/mission/reports/serverStatus.json``'s ``WeatherInfo``
    element (see ``readmodels.serveroverview`` and its parity test): a PRESET, a TEMPERATURE and a
    WIND, each already formatted for display — the read model owns the unit conversion and the
    rounding exactly as the embed's element does, so a page and the embed cannot round differently.
    Every field is an empty string when the bot did not report it; the card renders the empty state
    (:data:`NO_WEATHER_MESSAGE`) rather than a zero.
    """
    #: the cloud/weather preset ("Clear", "Dynamic", or a preset's own name), or ``''``
    preset: str = ""
    #: the mission's season temperature, e.g. ``"18.2 °C"``, or ``''``
    temperature: str = ""
    #: the surface wind, e.g. ``"180° / 5 kts"``, or ``''``
    wind: str = ""
    #: the altimeter setting: ``"1013 hPa / 29.92 inHg"``, or ``''``. The two figures are ALSO
    #: carried separately (:attr:`qnh_hpa` / :attr:`qnh_inhg`) for a card that stacks them.
    qnh: str = ""
    qnh_hpa: str = ""
    qnh_inhg: str = ""
    #: the cloud base, e.g. ``"1,000 ft"``, or ``''``
    cloudbase: str = ""
    #: the DYNAMIC weather's own two figures (``"4"`` and ``"1,000 ft"``), or ``''`` for a named
    #: preset and for clear skies — a preset carries no density or thickness of its own.
    density: str = ""
    thickness: str = ""
    #: the mission's visibility, e.g. ``"10,000 m / 6.21 SM"`` or ``"10 km / 6 SM (+)"``, or ``''``.
    #: The mission's OWN figure; a live server's fog reading is a page-level override (it needs the
    #: bot's ``getFog`` RPC, which a read model must not await).
    visibility: str = ""
    #: the wind at 6600 ft and at 26000 ft, same shape as :attr:`wind`, or ``''``
    wind_low: str = ""
    wind_high: str = ""
    #: the preset THUMBNAIL's path **relative to the DCS installation directory**
    #: (``clouds.preset.thumbnailName``, e.g. ``"Bazar/Effects/Clouds/Thumbnails/cloud_2.png"``), or
    #: ``''``. The bot reports it with the weather, and the picture itself sits in the GAME host's
    #: installation — not under the web root — so the page serves it through its own thumbnail route
    #: instead of putting a host path in ``<img src>``. A reported name that escapes that directory is
    #: refused by the route, never resolved.
    thumbnail: str = ""


@dataclass(frozen=True, slots=True)
class ExtensionView:
    """One extension as the server reports it: its NAME, its VALUE line and its version.

    Mirrors one entry of the bot's extension render (``Server.render_extensions``), which the status
    embed's ``ExtensionsInfo`` element prints as one field per extension. ``version`` is empty for an
    extension that reports none — the card then shows the value alone rather than a bare ``v``.
    """
    name: str = ""
    value: str = ""
    version: str = ""
    #: the value line split into TEXT and LINK parts (see :func:`link_parts`), so an extension that
    #: prints a URL renders it as a link the reader can press. ``value`` stays the raw line.
    parts: tuple[ValuePart, ...] = ()


@dataclass(frozen=True, slots=True)
class ValuePart:
    """One run of an extension's value line: TEXT, or text wearing a LINK, BOLD or ITALIC.

    ``href`` is always an absolute ``http(s)`` URL — the parser refuses every other scheme — and
    ``style`` is ``''``, ``'bold'`` or ``'italic'``. ``text`` is what the reader sees (the markdown
    label, or the URL itself for a bare one). The template renders a link as an anchor with
    ``target="_blank" rel="noopener noreferrer"``, a style as ``<strong>``/``<em>``, and everything
    else through Jinja's autoescaping, so an extension's own text can never become markup.
    """
    text: str = ""
    href: str = ""
    style: str = ""


#: The formatting an extension's value line may carry, in the order it is tried: a markdown LINK
#: ``[label](https://…)``, ``**bold**``, ``__italic__``, or a bare ``https://…`` URL. ONLY http(s)
#: matches a link, which is what keeps ``javascript:`` / ``data:`` / ``file:`` out of an href built
#: from operator data. Bold and italic must be NON-SPACE bounded (``**x**``, never ``** x **``) and
#: stay on ONE line, so ordinary prose — a stray ``*``, a multiplication, a snake_case key — is left
#: alone. Deliberately NOT supported: single ``*``/``_`` italic (the snake_case trap above), and
#: nesting (a link inside a bold run is bold text, not a link).
_MARKUP = re.compile(r"\[(?P<label>[^\]\n]+)\]\((?P<markdown>https?://[^\s)]+)\)"
                     r"|(?P<bold>\*\*(?=\S)(?P<bold_text>[^\n]+?)(?<=\S)\*\*)"
                     r"|(?P<italic>__(?=\S)(?P<italic_text>[^\n]+?)(?<=\S)__)"
                     r"|(?P<bare>https?://[^\s<>\"']+)")

#: punctuation a BARE url must not swallow when it ends a sentence ("see https://x.example." )
_TRAILING = ".,;:!?"


def value_parts(value) -> tuple[ValuePart, ...]:
    """An extension's value line as TEXT, LINK, BOLD and ITALIC parts, newlines included.

    The bot's own extensions write DISCORD formatting and links into their value lines (Tacview
    prints ``**Remote Ctrl [52675]**``, a kneeboard prints a markdown link), and rendering those
    verbatim leaves the operator reading asterisks and unable to open the link. Splitting the line
    into parts keeps the escaping with the template: only what the PARSER recognised is dressed, and
    every other character of the extension's own text is escaped as it always was.
    """
    text = str(value or "")
    if not text:
        return ()
    parts: list[ValuePart] = []
    cursor = 0
    for match in _MARKUP.finditer(text):
        if match.start() > cursor:
            parts.append(ValuePart(text=text[cursor:match.start()]))
        if match.group("markdown"):
            parts.append(ValuePart(text=match.group("label"), href=match.group("markdown")))
        elif match.group("bold"):
            parts.append(ValuePart(text=match.group("bold_text"), style="bold"))
        elif match.group("italic"):
            parts.append(ValuePart(text=match.group("italic_text"), style="italic"))
        else:
            href = match.group("bare")
            trailing = ""
            while href and href[-1] in _TRAILING:
                trailing = href[-1] + trailing
                href = href[:-1]
            parts.append(ValuePart(text=href, href=href))
            if trailing:
                parts.append(ValuePart(text=trailing))
        cursor = match.end()
    if cursor < len(text):
        parts.append(ValuePart(text=text[cursor:]))
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class LimitView:
    """One anti-cheat switch: its NAME, whether it is in force, and which family it belongs to.

    ``kind`` is ``"integrity"`` (the client-integrity flags: trial clients, pure clients/scripts/
    models/textures) or ``"export"`` (the DCS data-export switches, which external cheat tools read
    the mission through). The family matters because the two read OPPOSITE ways — an integrity flag
    in force PROTECTS the server, an export switch in force OPENS it — so the card labels the two
    groups rather than leaving a bare tick to be misread.
    """
    label: str = ""
    enabled: bool = False
    kind: str = "integrity"


@dataclass(frozen=True, slots=True)
class LaunchedPresetView:
    """Which weather preset a running mission was LAUNCHED with, as the node recorded it.

    The fact lives on the server's ``servers`` row (``launched_preset`` /
    ``launched_preset_temporary``), written by the NODE when it applies a preset at load time — NOT
    the mission's own reported weather (:class:`WeatherView`, which says what the sky IS, never which
    preset was chosen). It is keyed by the NAMED server, never by the instance slot it occupies.
    ``name`` is the preset NAME and is empty for a preset built on the spot;
    ``temporary`` marks that case. The pair renders as a label beside the weather block, and a load
    that applied no preset carries NO view at all (never an empty one), so the page shows nothing
    rather than claiming a preset that was not applied.
    """

    #: the applied preset's NAME, or ``''`` for a preset built on the spot (which has none)
    name: str = ""
    #: whether the applied preset was built for this launch alone (nothing saved to the preset files)
    temporary: bool = False


@dataclass(frozen=True, slots=True)
class ServerView:
    name: str
    node_name: str
    instance_name: str | None
    status: StatusView
    #: the port a player JOINS on (``settings.port``, DCS's default when unstated) — the row's
    #: address half beside :attr:`public_ip`. Deliberately not ``Server.port``, which is the server
    #: process's own bot port.
    port: int | None
    mission_name: str | None
    mission_seconds: int
    players: int
    active_players: int
    remote: bool
    #: the server's MAINTENANCE FLAG (``servers.maintenance``) — the persisted switch that keeps a
    #: server out of service, read here so the ROW can say it and the row's flag control
    #: (``pages/actions``) can be gated on it. It is NOT part of :attr:`status`: a flag is not a
    #: power state, and the two are independent (``MAINTENANCE.md`` §1). Defaulted, so a producer
    #: that predates the field still builds a row.
    maintenance: bool = False
    #: the link to the server's own page (``/fleet/<encoded-name>``), built by
    #: :func:`~.servers.server_url` — the affordance that opens the row. Empty renders plain text.
    link: str = ""
    #: the name the operator reads (``Server.display_name``, the DCS-side name), falling back to
    #: :attr:`name`. Read by the SERVER OVERVIEW page's card title; the tables keep using
    #: :attr:`name` (the identity every route and link keys on). Defaulted for the same reason as
    #: ``maintenance``.
    display_name: str = ""
    #: the slots a real player can take (``settings.maxPlayers`` less the bot's observer slot), or
    #: ``None`` when the source does not carry it. The overview card renders the player count as
    #: ``used / max`` like the embed's author line.
    max_players: int | None = None
    #: the current map (``Mission.map``), or ``None``. An embed field the overview card mirrors.
    map_name: str | None = None
    #: the formatted mission clock the card shows as its runtime/uptime — the SAME
    #: ``Mission.mission_time`` :attr:`mission_label` formats, exposed as its own field so the card
    #: reads the embed's "Runtime" fact rather than re-deriving it. Defaulted to ``''``.
    runtime: str = ""
    #: the server's weather as the bot reports it, or ``None`` when the mission carries none. The
    #: overview card's weather block; ``None`` renders :data:`NO_WEATHER_MESSAGE`.
    weather: WeatherView | None = None
    #: the node's publicly reachable IP (``node.public_ip``), or ``''``. The overview card renders it
    #: together with :attr:`port` as ``ip:port``, mirroring the embed's per-server block
    #: (``plugins/mission/status.ServerInfo`` / ``All``). Defaulted for the same reason as the other
    #: late fields, and empty for a source that carries no ``public_ip``.
    public_ip: str = ""
    #: whether a PASSWORD is required to join (``settings.password`` non-empty). The overview card
    #: and the Servers table's status cell render a LOCK INDICATOR only — never the password VALUE
    #: (the web page has no ``show_passwords`` gate to honour, so it errs on the side of never
    #: disclosing the cleartext), which is why this is a boolean and not the string. ``False``
    #: renders no indicator.
    locked: bool = False
    #: the formatted time until the scheduled restart (``utils.format_time``, the same formatter the
    #: embed's per-server block uses), or ``''`` when no restart is scheduled or the server is in
    #: maintenance. The overview card shows it while the server is running. Defaulted to ``''``.
    restart_in: str = ""
    #: the mission's own clock as a reader reads it — ``Mission.date`` + ``start_time`` + the elapsed
    #: ``mission_time``, formatted exactly as the embed's "Date / Time in Mission" field does, or
    #: ``''``. The embed puts the runtime/restart pair in that same field; the card shows
    #: :attr:`runtime` and :attr:`restart_in` instead, which are the same two figures.
    mission_date: str = ""
    #: the seats in use per side — ``"1 / 20"`` for blue and for red — for a server whose coalitions
    #: are DCS-side. Empty when the mission reports no slot counts.
    slots_blue: str = ""
    slots_red: str = ""
    #: whether this server drives DISCORD coalition roles (``server.locals['coalitions']``). The
    #: embed prints "Coalitions: Yes" INSTEAD of the slot counts in that case, because the seats are
    #: assigned by the role switch rather than by the mission; the card does the same.
    coalitions: bool = False
    #: the anti-cheat switches this server runs with — the client-integrity flags the embed's
    #: "Client Limits" field lists AND the DCS data-export switches, each row carrying whether it is
    #: IN FORCE. ALL of them are present, so a reader can see what is off as clearly as what is on:
    #: the embed only prints the flags that are set, which hides the holes in a server's protection.
    restrictions: tuple[LimitView, ...] = ()
    #: the DCS build the server's node reports (``node.dcs_version``), or ``''``. Half of the embed's
    #: footer; the other half, the bot's own version, belongs to the console and is read there.
    dcs_version: str = ""
    #: which weather preset the running mission was LAUNCHED with, or ``None`` when the load applied
    #: none. Read off the ``servers`` record the node writes, never off the live server object;
    #: ``None`` renders no label, so a launch nobody picked a preset for claims nothing. Defaulted for
    #: the same reason as the other late fields.
    launched_preset: LaunchedPresetView | None = None

    @property
    def running(self) -> bool:
        """Whether a player can join: RUNNING or the deliberate PAUSED. The ONE statement of the
        fact, read by the overview card and by :attr:`Overview.running_count` so the count and the
        cards cannot disagree. LOADING is NOT up (a server still loading is not joinable); SHUTDOWN,
        STOPPED and UNREGISTERED are not either.
        """
        return self.status.word in ("RUNNING", "PAUSED")

    @property
    def mission_label(self) -> str:
        """``2h14m`` / ``41m`` / ``12s`` — one rendering, so the page cannot format it twice."""
        return format_duration(self.mission_seconds)


@dataclass(frozen=True, slots=True)
class PlayerView:
    name: str
    ucid: str
    server_name: str
    slot: str
    active: bool
    #: the link to the own page of the server the player is on (``/fleet/<encoded-name>``), built
    #: by :func:`~.servers.server_url`. Empty renders the name as plain text.
    link: str = ""
    #: the link to the PLAYER's own page (``/players/<encoded-ucid>``), built by
    #: :func:`~.players.player_url` — the same door a directory row's name opens, so a player is one
    #: click from its overview wherever it is listed. Empty renders the name as plain text.
    page: str = ""
    #: the side the player is on (``Red``/``Blue``/``Neutral``), read from ``Player.side``. EMPTY for
    #: a player who has not picked one — the row then renders its "nothing here" placeholder rather
    #: than a side the player is not on.
    coalition: str = ""


@dataclass(frozen=True, slots=True)
class LogLine:
    time: str
    level: str
    css: str
    text: str


@dataclass(frozen=True, slots=True)
class LogTail:
    path: str
    available: bool
    message: str
    lines: tuple[LogLine, ...]
    #: the level filter IN FORCE (a :data:`~.logtail.LEVEL_FILTERS` key), and the choices the panel
    #: offers as ``(key, label)`` pairs. On the record so the template reads the panel's state from
    #: the same source as its lines, instead of a second list typed into the markup.
    level: str = ""
    levels: tuple[tuple[str, str], ...] = ()


# ------------------------------------------------------------------------------ aggregation


@dataclass(frozen=True, slots=True)
class Overview:
    """Everything the dashboard renders, in one record — the page's only data source."""
    status: SourceStatus
    nodes: tuple[NodeView, ...]
    instances: tuple[InstanceView, ...]
    servers: tuple[ServerView, ...]
    players: tuple[PlayerView, ...]
    log: LogTail
    #: True when the view is empty BECAUSE OF THE CALLER'S SCOPE (``managed_by``): the source wrapper
    #: sets it, and the empty-state copy reads it so a hoster is told the truth instead of "no
    #: servers are registered on this cluster" (spec §10.6). False for a genuinely empty cluster and
    #: for an unscoped viewer.
    scoped_empty: bool = False

    @property
    def server_count(self) -> int:
        return len(self.servers)

    @property
    def running_count(self) -> int:
        return sum(1 for server in self.servers if server.running)

    @property
    def paused_count(self) -> int:
        return sum(1 for server in self.servers if server.status.word == "PAUSED")

    @property
    def player_count(self) -> int:
        return len(self.players)

    @property
    def node_count(self) -> int:
        return len(self.nodes)

    @property
    def online_node_count(self) -> int:
        return sum(1 for node in self.nodes if node.online)

    @property
    def instance_count(self) -> int:
        return len(self.instances)


def format_duration(seconds: int | None) -> str:
    """A compact duration for a mission/population figure. ``0s`` for nothing, never blank."""
    total = int(seconds or 0)
    if total < 0:
        total = 0
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"