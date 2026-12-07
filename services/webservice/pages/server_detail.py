"""The per-server page and its **Configuration** tab — and the **Missions** tab, the **Scheduler** tab,
the **Mods** tab, the **Music** tab and the mission download.

A server gets its own page: Overview / Players / Statistics / Missions / Scheduler / Mods / Music /
Log / Events plus a Configuration tab. The Music tab carries the radios
``config/services/music.yaml`` configures for THIS server; it declares no capability of its own and
is offered on one computed predicate (:func:`music_tab_gate`) that the tab strip, the tab in force
and the crafted request all read. The module adds four routes — ``GET /fleet/{name:path}`` (the ``:path`` converter
carries a name containing ``/``), ``GET /fleet/{name:path}/status`` (the status poll), ``GET
/fleet/{name:path}/missions/download`` (the Missions tab's one read control) and the two log
routes (``.../log/window`` and ``.../log/download``) — registered FIRST so the page's greedy converter
cannot swallow them, and reuses the shell, the sidebar, the table component and the read models rather
than inventing a second page framework.

The name is resolved through :func:`services.webservice.pages.dashboard.scoped_server`, so the hoster
scope and the not-found refusal come for free. The page keeps the gate ``/fleet`` has
(``servers.view``); the Configuration tab is gated on its own capability ``servers.config``
(``Admin`` only, NO scope grant — a server's config carries secrets), and the Missions tab and its
download on ``missions.view`` (the server page's own read roles PLUS a scope grant, so a hoster sees
their own servers' missions).

A capability gates the TAB and its request, not merely its markup: a viewer without ``servers.config``
sees no Configuration tab (and a manual ``?tab=configuration`` is REFUSED with the console's own 403),
a viewer without ``missions.view`` sees no Missions tab (and ``?tab=missions`` is REFUSED), a viewer
without ``scheduler.view`` for THIS server sees no Scheduler tab (and ``?tab=scheduler`` is REFUSED
with that requirement; the wizard's steps additionally need ``scheduler.write`` for this server, so a
reader is never shown a disabled control), a
viewer without ``mods.view`` sees no Mods tab (and ``?tab=mods`` is REFUSED — its body is the mods page
module's own, reached only through this tab's branch), and the download route carries the same
``missions.view`` the tab's link reads — never hidden-and-served.

Only the READ lives here; the config WRITE is a single POST in ``pages/actions.py`` (the action
``set_server_config``), which the tab's form posts straight to. This module adds no write handler and
no second write path. The Missions tab touches no mission file: the list and the bytes both come
through the mission plugin's READ actions (``pages/actions.mission_list`` / ``download_mission``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

# THE CACHED-RPC decorator the bot itself uses for the same two reads (``status.get_visibility``):
# an Overview card's optional data is reused for a window instead of asked for on every render.
from core.utils import cache_with_expiration

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, \
    StreamingResponse

from .. import (config_hints, i18n, mount, permissions, readmodels, scheduler_plan, session,
                weather_fields)
# THE console's ONE DCS-install path rule (root lookup, name-shape refusal, read cap): the thumbnail
# route below and the cloud-preset routes in ``pages/presets`` read it from the SAME module.
from ..dcs_install import PRESET_IMAGE_MAX_BYTES, PRESET_IMAGE_MEDIA_TYPE, preset_image_file
# THE ONE guarded sentence renderer (``say``) the write dialogs use: the log-window JSON messages are
# rendered for the REQUEST's language here, server-side, so the JavaScript carries no translation
# logic (``templating.SENTENCE_GLOBAL``).
from ..templating import SENTENCE_GLOBAL
from ..readmodels import chattail as chat_tail
from ..readmodels import dcslog as dcs_log
from ..readmodels import serverconfig as server_config
from ..readmodels.access import attr
from ..readmodels.model import ExtensionView, value_parts
from ..readmodels.players import player_views
from ..readmodels.servers import format_visibility, server_url, server_view
from ..readmodels import views as view_model
# THE console's CLUSTER roles: a cluster role is never a "manager ONLY", so the config tab's manager
# scope grant excludes one — the same rule the write action applies.
from ..scope import CLUSTER_ROLES
# THE MANAGER DENY-LIST: the ONE declaration (``core.server_config``) the write actions also read, so
# the rows this page OMITS and the keys the action refuses cannot disagree. Imported here — a page
# module — and never in a read model, which stays free of ``core``.
from core.actions import action_available, read_action
from core.server_config import CHANNELS_ITEM, MANAGER_DENIED
from . import actions as actions_page
from . import dashboard as dashboard_page
from . import live as live_page
from . import logs as logs_page
from . import mods as mods_page
from . import nodes as nodes_page
from . import presets as presets_page
from . import servers as servers_page
from . import statistics as statistics_page
# THE SCHEDULER TAB'S OWN RESOURCE: the Settings area owns the file, its reader and its capability,
# so the tab reads the capability from that module rather than re-spelling ``settings.view``. There
# is no cycle — ``settings`` imports no page module that imports this one.
from . import settings as settings_page

__all__ = [
    "CRUMB_GROUP", "SERVER_DETAIL_PATH", "SERVER_DETAIL_CAPABILITY",
    "CONFIG_CAPABILITY", "CONFIG_ROLES", "CONFIG_TAB",
    "MISSIONS_TAB", "MISSIONS_CAPABILITY", "MISSIONS_ROLES",
    "SCHEDULER_TAB", "SCHEDULER_CAPABILITY", "SCHEDULER_WRITE_CAPABILITY",
    "SCHEDULER_FILE_KIND", "SCHEDULER_FILE_NAME", "scheduler_write_refused",
    "SCHEDULER_STATE_PLAN", "SCHEDULER_STATE_EMPTY", "SCHEDULER_STATE_NO_PLUGIN",
    "SCHEDULER_STATE_NO_FILE", "SCHEDULER_NO_PLUGIN", "SCHEDULER_NO_FILE", "SCHEDULER_NO_PLAN",
    "SCHEDULER_EMPTY", "SCHEDULER_SETTINGS_LINK", "scheduler_file",
    "MODS_TAB", "MODS_VIEW_CAPABILITY",
    "MUSIC_TAB", "MUSIC_READ_ACTION", "MUSIC_NO_ACTIONS", "MUSIC_NO_RADIOS",
    "music_service", "music_radios_declared", "music_tab_gate", "music_request_refused",
    "music_playlist_url", "music_view_allowed", "music_page_module", "music_vocabulary",
    "MUSIC_TAB_TARGET", "MUSIC_TAB_STREAM_PATH", "MUSIC_TAB_FRAGMENTS_PATH",
    "music_tab_stream_path", "music_tab_fragments_path", "music_tab_fragment",
    "music_tab_render_for", "music_tab_event_stream", "music_tab_live", "refuse_without_music_view",
    "add_music_tab_stream_routes",
    "CHAT_TAB", "CHAT_READ_ACTION", "CHAT_REFUSED_SENTENCE", "CHAT_STREAM_PATH",
    "chat_tab_gate", "chat_request_refused", "chat_stream_path", "chat_event_stream",
    "add_chat_stream_route",
    "MISSIONS_DOWNLOAD_PATH", "MISSIONS_DOWNLOAD_MAX_BYTES", "MISSIONS_DOWNLOAD_MEDIA_TYPE",
    "LOG_TAB", "LOG_READ_CAPABILITY", "LOG_WINDOW_PATH", "log_window_path",
    "EVENTS_TAB", "LOG_DOWNLOAD_PATH", "LOG_DOWNLOAD_MAX_BYTES", "log_download_path",
    "SERVER_STATUS_PATH", "SERVER_STATUS_SECONDS", "server_status_path",
    "log_artifacts", "debug_plugin_active",
    "EMBED_BUILDER_PATH", "EMBED_FIELD_COVERAGE", "EMBED_FIELDS_NOT_COVERED", "embed_field_selection",
    "TAB_ORDER", "OPTIONAL_TAB_ORDER", "TAB_LABELS", "STATISTICS_TAB", "DEFAULT_TAB",
    "CONFIG_TEMPLATE",
    "PAGE_TITLE_SUFFIX", "capabilities", "nav_items", "add_routes",
    "normalise_tab", "tabs_for", "tab_views", "config_request_refused", "tab_request_refused",
    "mission_download_path", "mission_rows", "add_mission_download_route",
    "MISSIONS_FILTER_FIELD", "mission_filter_text", "filter_mission_rows",
    "add_server_status_route", "add_preset_image_route", "PRESET_IMAGE_PATH",
    "PRESET_IMAGE_MAX_BYTES", "PRESET_IMAGE_MEDIA_TYPE", "preset_image_path", "preset_image_file",
    "MISSION_WEATHER_PATH", "mission_weather_path", "add_mission_weather_route",
    "MISSION_WEATHER_NODE_OFFLINE",
    "schedule_view", "SCHEDULE_GLYPHS",
]

log = logging.getLogger(__name__)

#: renders in the top bar's breadcrumb (chrome), same group as the Servers list page
CRUMB_GROUP = servers_page.lists_page.CRUMB_GROUP

#: the per-server route. The ``{name:path}`` CONVERTER is deliberate: the ONE encoder
#: (:func:`~..readmodels.servers.server_url`) encodes every reserved character — including ``/``,
#: which it writes as ``%2F`` — so a server name may contain slashes. The ASGI server decodes the
#: request path (``%2F`` -> ``/``) BEFORE routing, which turns the name into MORE than one path
#: segment and makes the default ``{name}`` converter (``[^/]+``) fail to match: the request lands on
#: 404 instead of the page. ``{name:path}`` matches ``.*`` (slashes included), so the decoded name
#: arrives whole and :func:`dashboard.scoped_server` resolves it exactly as it does for any other
#: name. NO second decode is applied on purpose: the server has already decoded the path, so a
#: ``name`` holding a literal percent-escape (``%2F`` typed as characters, encoded ``%252F``) would
#: be corrupted by one. The link SHAPE is unchanged — the path is still ``/fleet/<encoded-name>``
#: — so every bookmarked, logged or pinned URL keeps working.
SERVER_DETAIL_PATH = "/fleet/{name:path}"

#: The page keeps the same gate the Servers list page has (``servers.view``).
SERVER_DETAIL_CAPABILITY = servers_page.SERVERS_CAPABILITY

#: The capability that gates the CONFIGURATION TAB and the request for it. Declared with
#: ``roles=("Admin",)`` and a SCOPE GRANT: an Admin reads everything, and a MANAGER (an identity whose
#: scope holds a server's ``managed_by``) may open the tab for THEIR servers — the denied rows
#: (``core.server_config``) are OMITTED (not built), and the write action refuses a denied key. A DCS Admin
#: gets no capability: ``allows`` needs the ``Admin`` role OR a managing scope, and a DCS Admin's
#: ``Scope.cluster`` is a ROLE's scope, never a managing one (``scope.manages_any_server``).
CONFIG_CAPABILITY = "servers.config"
CONFIG_ROLES: tuple[str, ...] = ("Admin",)

#: The capability that gates the MISSIONS TAB, the link to it and the mission-download route.
#: Declared with the SAME read roles as the server page (``servers.view``) PLUS a scope grant, so a
#: hoster (a manager) sees the missions of THEIR servers and nobody else's — the link, the request
#: refusal and the download route all read THIS one predicate through ``permissions.allows``.
MISSIONS_CAPABILITY = "missions.view"
MISSIONS_ROLES: tuple[str, ...] = servers_page.SERVERS_ROLES

#: the tab that carries a server's mission list
MISSIONS_TAB = "missions"

#: THE STATISTICS TAB — the strategic, period-based figures for THIS server, the same body the
#: Admin-only Statistics page renders for the whole installation (``pages.statistics``). It declares
#: no capability and no scope of its own: the server page already resolved this server through the
#: scoped source, so a viewer who may open the page may read the figures of the server they opened,
#: and nobody reaches this tab for a server outside their scope. The page stays Admin-only because an
#: UNNAMED read is installation-wide, which this tab never is.
STATISTICS_TAB = statistics_page.TAB_KEY

#: THE MODS TAB — the server's own ``SavedGames`` packages. Its body is the mods page module's own
#: shared template (:func:`..pages.mods.tab_context`); the tab's key, its place in the ORDER and the
#: capability it is offered on belong to this page, which owns the tab strip. The capability is the
#: page module's ``mods.view`` — declared there, WITH a scope grant, so a manager reaches the mods of
#: THEIR servers and nobody else's.
MODS_TAB = mods_page.MODS_TAB
MODS_VIEW_CAPABILITY = mods_page.MODS_VIEW_CAPABILITY

#: THE MUSIC TAB — the radios ``config/services/music.yaml`` configures for THIS server. It declares
#: NO capability of its own: the page already resolved this server through the scoped source, so
#: whoever may open the page may read the radios of the server they opened. Its three writes DO take
#: one (``music.control``, declared with the other write routes in ``pages/actions.py``), which is
#: what keeps a reader a reader.
MUSIC_TAB = "music"

#: the READ the tab consumes: the music plugin's own action names a server's radios. The tab is
#: offered only while it is registered (:func:`music_tab_gate`), so an installation without the
#: plugin draws no tab and a crafted ``?tab=music`` is refused rather than served empty.
MUSIC_READ_ACTION = "get_music_radios"

#: THE SECOND GATE FACT: the radios the service states for this server, read MASTER-SIDE through the
#: service's own ``get_config`` — the process's copy of ``config/services/music.yaml``, with the
#: server's own block merged over ``DEFAULT``. Music may be enabled cluster-wide and configured for
#: two servers out of six, so "the plugin is loaded" alone must never draw the tab.
MUSIC_NO_ACTIONS = i18n._("The music plugin is not loaded in this process, so this server's radios "
                          "cannot be read or changed here.")
MUSIC_NO_RADIOS = i18n._("This installation configures no radio for this server, so there is nothing "
                         "to show. A radio is a block under 'radios:' in this server's own section of "
                         "config/services/music.yaml, or in the DEFAULT section it inherits.")

#: THE MUSIC TAB'S LIVE PLAYER. The tab's player region is one swap target, re-rendered by the
#: console's own stream (``pages/live.stream_frames`` + ``static/shell.js``) at the music page's
#: cadence, so a Skip pressed on the tab shows the new track without a reload. The id is the contract
#: between this module, ``music_body.html`` and ``static/shell.js``; the fragment is the INNER html, so
#: the wrapper owns the id.
MUSIC_TAB_TARGET = "mus-tab-players"
#: the two ``/api`` paths of the server-scoped stream. Under ``/api`` so an EventSource is answered
#: with a status and a JSON body, never with a redirect it cannot follow. ``{name:path}`` for the same
#: reason the page route uses it: a server name may contain slashes.
MUSIC_TAB_STREAM_PATH = "/api/server/{name:path}/music/stream"
MUSIC_TAB_FRAGMENTS_PATH = "/api/server/{name:path}/music/fragments"

#: THE CHAT TAB — the server's in-game chat, read from the ring the mission plugin's listener fills.
#: It declares no capability of its own: the page already resolved this server through the scoped
#: source. Its ONE write is the EXISTING ``message_server`` action (``servers.message``), posted by
#: the composer with the page's own one-shot confirm token — there is no second write path.
CHAT_TAB = "chat"

#: the READ the tab consumes: the mission plugin's ``chat_history`` action, which reads the ring its
#: ``onChatMessage`` listener writes. The tab is offered only while it is registered
#: (:func:`chat_tab_gate`), so an installation without the mission plugin draws no tab and a crafted
#: ``?tab=chat`` is refused rather than served empty.
CHAT_READ_ACTION = "chat_history"

#: the sentence a request for the Chat tab gets while the mission plugin is not registered.
CHAT_REFUSED_SENTENCE = i18n._("The Chat tab is only offered while the mission plugin is active "
                               "for this server.")

#: THE CHAT STREAM route — the tab's live read of the ring. Under ``/api`` like the Music tab's two
#: doors, ``{name:path}`` for the same reason: a server name may contain slashes.
CHAT_STREAM_PATH = "/api/server/{name:path}/chat/stream"

CONFIG_TEMPLATE = "server_detail.html"
PAGE_TITLE_SUFFIX = " — DCSServerBot"

#: THE SCHEDULER TAB — one server's plan (``config/plugins/scheduler.yaml``). Its READ takes the
#: scheduler's own ``scheduler.view`` (``Admin``/``DCS Admin`` by role, a manager by scope grant),
#: and its WRITE takes ``scheduler.write``; both are then narrowed to the server in hand by
#: :func:`settings.scheduler_access` — the ONE per-server decision the strip, the tab refusal, the
#: landing and both POST doors read. Expert Mode stays ``Admin`` only (``scheduler.expert``).
SCHEDULER_TAB = "scheduler"
SCHEDULER_CAPABILITY = settings_page.SCHEDULER_VIEW_CAPABILITY
SCHEDULER_WRITE_CAPABILITY = settings_page.SCHEDULER_WRITE_CAPABILITY

#: the wizard's step rail: one entry per step, ``(value, label, blurb)``. The value is what the URL
#: carries, so it is the same string ``scheduler_plan.normalise_step`` validates against.
SCHEDULER_STEP_LABELS: tuple[tuple[str, str, str], ...] = (
    ("1", i18n._("When it runs"), i18n._("the week")),
    ("2", i18n._("Startup"), i18n._("mission, presets")),
    ("3", i18n._("Actions (restart, rotate, etc.)"), i18n._("one trigger, options by method")),
    ("4", i18n._("Warnings"), i18n._("the countdown before")),
    (scheduler_plan.SCHEDULER_REVIEW_STEP, i18n._("Review & save"),
     i18n._("the block and the write")),
)

#: the scheduler file the tab reads, in the Settings area's own vocabulary (a plugin's global config)
SCHEDULER_FILE_KIND = settings_page.KIND_PLUGIN
SCHEDULER_FILE_NAME = "scheduler"
#: THE REVIEW PANEL'S COMPLETION HINTS — a read of the scheduler plugin's OWN schema as JSON
#: (:mod:`services.webservice.config_hints`), a sibling of the check that panel posts to.
SCHEDULER_HINTS_PATH = settings_page.SCHEDULER_SAVE_PATH + "/hints"

#: what the tab has to say about itself, as four exclusive states. ``plan`` is the only one that
#: renders a plan; the other three each render their own sentence and a way to Settings, because a
#: tab that cannot answer must say why rather than draw an empty shell.
SCHEDULER_STATE_PLAN = "plan"
SCHEDULER_STATE_EMPTY = "empty"
SCHEDULER_STATE_NO_PLUGIN = "no-plugin"
SCHEDULER_STATE_NO_FILE = "no-file"

#: each state's own sentence. Every one of them names what is MISSING and points at Settings, because
#: the file is read and written there and a tab that cannot answer must not draw an empty shell.
SCHEDULER_NO_PLUGIN = i18n._("The scheduler plugin is not loaded in this process, so this server's "
                             "plan cannot be read here. The file itself is still readable and "
                             "editable in Settings.")
SCHEDULER_NO_FILE = i18n._("This installation has no scheduler configuration file, so there is no "
                           "plan to show. Create it in Settings, or install the scheduler plugin.")
SCHEDULER_EMPTY = i18n._("The scheduler configuration carries nothing for this server, so nothing "
                         "is scheduled for it.")
SCHEDULER_NO_PLAN = i18n._("The scheduler plugin could not answer for this server, so there is no "
                           "plan to show here. The file itself is still readable and editable in "
                           "Settings.")
SCHEDULER_SETTINGS_LINK = i18n._("Open in Settings")

#: the tab that carries the DCS configuration
CONFIG_TAB = "configuration"

#: THE LOG TAB — the server's OWN DCS log (``{instance.home}/Logs/dcs.log``), tailed. Its
#: capability is the CLUSTER LOG PANEL's own ``logs.view`` (``Admin`` only, no scope grant): the log
#: carries UCIDs and IPs, so who may read this tab is exactly who may read ``/logs`` — no new
#: capability is invented, and the tab's link, the ``?tab=log`` refusal and the window route all read
#: THIS one predicate.
LOG_TAB = "log"
LOG_READ_CAPABILITY = logs_page.LOGS_CAPABILITY

#: THE EVENTS TAB — the debug plugin's ``events.log``, offered ONLY while the ``debug`` plugin is
#: active for the server (see :func:`debug_plugin_active`). It reads the same way the log tab does
#: (tail, page back, level filter) and its downloads cover ONLY ``events.log`` / ``events.log.old``.
EVENTS_TAB = "events"

#: the ONE sentence a request for the Events tab's data gets while the debug plugin is off — used by
#: BOTH the page's tab refusal and the window/download routes, so the console says it one way. Marked
#: so the extractor sees it; the window route renders it for the request's language (see ``_rendered``).
EVENTS_REFUSED_SENTENCE = i18n._("The Events tab is only offered while the debug plugin is active "
                                 "for this server.")

#: THE LOG-WINDOW route — a literal TEMPLATE path with the server's own ``{name:path}`` prefix (so a
#: name containing ``/`` still resolves, exactly as the page route does) plus one fixed suffix. It
#: answers GET with JSON: a window of the server's log, at ``?offset=`` (follow) or ``?behind=``
#: (page back), filtered by ``?level=`` and (for the Events tab) selected by ``?which=events``. It is
#: registered BEFORE the page route so the suffix is not swallowed by the greedy ``{name:path}`` of
#: ``GET /fleet/{name}``.
LOG_WINDOW_PATH = "/fleet/{name:path}/log/window"

#: THE LOG-DOWNLOAD route — one artifact's own READ control. The artifact is named by an IDENTITY
#: from the tab's own listing (a file NAME, never a path) and RE-RESOLVED against a fresh enumeration
#: in the route, so nothing a request states is ever joined to a directory. Registered BEFORE the page
#: route for the same greedy-converter reason as the window route.
LOG_DOWNLOAD_PATH = "/fleet/{name:path}/log/download"

#: THE STATUS route — the server page's own status poll. A GET answering the CURRENT status as
#: the markup the page itself renders (the partial ``_server_status.html``), so the mark "at the top"
#: of the page and the Overview card's copy of it keep up with the server WITHOUT a reload. The page
#: is NOT wired to the console's live path (that is the dashboard's SSE stream, whose fragments are
#: dashboard-shaped); the status therefore has its OWN poll — ONE updater for ONE fact. Registered
#: BEFORE the page route so the greedy ``{name:path}`` of ``GET /fleet/{name}`` cannot swallow it.
SERVER_STATUS_PATH = "/fleet/{name:path}/status"

#: how often the status poll asks (seconds) — carried to the page as ``data-server-status-seconds``.
#: The status is a single small mark, so it does not need the log follower's tighter cadence.
SERVER_STATUS_SECONDS = 10

#: THE PRESET-THUMBNAIL route — the mission editor's own picture of the cloud preset the server is
#: running. The file lives in the GAME host's DCS installation (``clouds.preset.thumbnailName`` is
#: relative to it), so it is not under the web root and its path must never reach an ``<img src>``:
#: the route resolves the reported name ON the server's node and hands the bytes back. It answers
#: GET, changes nothing (no state, no CSRF), and declares the server page's own ``servers.view``
#: through the SCOPED lookup, so the picture is exactly as reachable as the card that shows it.
#: Registered BEFORE the page route, whose greedy ``{name:path}`` would otherwise swallow the suffix.
PRESET_IMAGE_PATH = "/fleet/{name:path}/weather/preset.png"

# ``PRESET_IMAGE_MAX_BYTES`` and ``PRESET_IMAGE_MEDIA_TYPE`` are the SAME objects imported from
# ``..dcs_install`` at the top of this module — the thumbnail route below reads them here, so a change
# to the ONE cap in ``dcs_install`` reaches it without a second literal to keep in step.

#: THE MISSION-WEATHER read route — the launch dialog's own "read the mission's weather" control. A GET
#: answering JSON: the mission's weather as the wizard's own dotted-key values plus the mission's FILE
#: NAME for the dialog's line. It reads a file OFF the server's node, so the MISSION is an index or a
#: logical name the ACTION resolves against the server's own list — never a path the request states.
#: A READ: no CSRF, no audit, nothing written. Registered BEFORE the page route, whose greedy
#: ``{name:path}`` would otherwise swallow the suffix.
MISSION_WEATHER_PATH = "/fleet/{name:path}/weather/mission.json"

#: HOW LONG THE OVERVIEW TAB'S OWN OPTIONAL READS ARE REUSED (seconds). Each is an RPC or a plugin
#: lookup, so each is cached rather than repeated on every render: the server's extension render
#: (``render_extensions``), and the live fog reading behind the visibility figure
#: (``getFog`` — the bot's status embed caches the same read for 300 s).
EXTENSIONS_SECONDS = 60
LIVE_VISIBILITY_SECONDS = 300

#: how long the extensions RPC may take before the card is simply left out. A page render must not
#: wait a minute on a slow node for a decorative list: the request is left running (the node's own
#: cache is filled by it) and this render answers without it.
EXTENSIONS_TIMEOUT_SECONDS = 5.0

#: the scheduler's day states and the glyph each one renders as. The letters are the bot's own
#: (``plugins/scheduler``: Y/N/P), so this map is a rendering of that vocabulary, never a second
#: declaration of it.
SCHEDULE_GLYPHS: dict[str, str] = {"Y": "✅", "N": "❌", "P": "☑️"}

#: HOW MUCH OF A LOG THIS CONSOLE HANDS OVER IN ONE RESPONSE — the SAME cap the node-log download
#: already declares (``pages/nodes.LOG_DOWNLOAD_MAX_BYTES``, 10 MiB), named through it rather than
#: re-spelled, so "the console's download cap" has ONE number. A log above it is REFUSED with its own
#: sentence (naming the size, the limit and the path) — never a silent truncation, never a big blob
#: through the database.
LOG_DOWNLOAD_MAX_BYTES = nodes_page.LOG_DOWNLOAD_MAX_BYTES

#: every tab, in render order. Overview/Players/Statistics are offered to any viewer of the page
#: (the page's own scoped resolution already decided WHICH servers they can open); ``missions``
#: only to a viewer holding ``missions.view``; ``scheduler`` only to a viewer holding
#: ``scheduler.view`` for THIS server (``scheduler_access``); ``mods`` only to a viewer holding
#: ``mods.view`` (the mods page module's own capability); ``log`` only to a viewer holding
#: ``logs.view`` (the cluster log panel's own capability, ``Admin`` only); ``configuration`` only to a
#: viewer holding ``servers.config``.
TAB_ORDER: tuple[str, ...] = ("overview", "players", STATISTICS_TAB, MISSIONS_TAB, SCHEDULER_TAB,
                              MODS_TAB, MUSIC_TAB, CHAT_TAB, LOG_TAB, EVENTS_TAB, CONFIG_TAB)
OPTIONAL_TAB_ORDER: tuple[str, ...] = ("overview", "players", STATISTICS_TAB, MISSIONS_TAB,
                                       SCHEDULER_TAB, MODS_TAB, MUSIC_TAB, CHAT_TAB, LOG_TAB,
                                       EVENTS_TAB)

TAB_LABELS: dict[str, str] = {
    "overview": i18n._("Overview"), "players": i18n._("Players"), MISSIONS_TAB: i18n._("Missions"),
    # the tab wears the Statistics page's OWN word, so the product spells the area one way
    STATISTICS_TAB: statistics_page.NAV_LABEL,
    SCHEDULER_TAB: i18n._("Scheduler"),
    # the tab strip uses the mods area's OWN word, so a page name cannot be spelled two ways
    MODS_TAB: mods_page.MODS_LABEL,
    # the music area's own word, for the same reason: the tab and the music pages name one area
    MUSIC_TAB: i18n._("Music"),
    CHAT_TAB: i18n._("Chat"),
    LOG_TAB: i18n._("Log"), EVENTS_TAB: i18n._("Events"), CONFIG_TAB: i18n._("Configuration"),
}

DEFAULT_TAB = "overview"

# ---------------------------------------------------------------------------------------------
# THE OVERVIEW TAB'S EMBED PARITY (moved here from the removed standalone page). The tab mirrors the
# bot's server-status embed (``plugins/mission/status.py``, element list
# ``plugins/mission/reports/serverStatus.json``); this declaration is where the facts the tab shows
# and the ones it deliberately omits are listed, and ``tests/test_webui_server_overview.py`` fails the
# moment the embed grows a field the tab neither shows nor documents. The FIELD SELECTION is shared
# rather than copied: the read model (``readmodels.servers.server_view``) produces the same weather
# facts the embed's ``WeatherInfo`` element does, in the same units and rounding.
# ---------------------------------------------------------------------------------------------

#: The EMBED BUILDER whose field selection the tab mirrors — the bot's server-status report. Its
#: element list is ``plugins/mission/reports/serverStatus.json``; the element classes that call
#: ``add_field`` live beside it in ``status.py``. Read by :func:`embed_field_selection` and by the
#: parity test, from ONE place.
EMBED_BUILDER_PATH = Path(__file__).resolve().parents[3] / "plugins" / "mission" / "status.py"

#: ``add_field(name=...)`` where the name is a LITERAL string (single- or double-quoted). Calls whose
#: name is an expression (a variable, ``ext['name']``, ``utils.print_ruler(...)``) do not match and
#: are counted separately — see :func:`embed_field_selection`.
_ADD_FIELD = re.compile(r"add_field\(\s*name\s*=\s*(?P<name>'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")")

#: embed field label -> the tab fact (an i18n msgid) that CARRIES it. The value is what the Overview
#: tab renders, so the parity test can assert the label reaches the page. Keyed by the embed's own
#: field name, exactly as ``status.py`` writes it.
EMBED_FIELD_COVERAGE: dict[str, str] = {
    "Map": i18n._("Map"),
    "Temperature": i18n._("Temperature"),
    "Clouds": i18n._("Weather"),
    "Weather": i18n._("Weather"),
    "Visibility": i18n._("Visibility"),
    "Date / Time in Mission": i18n._("Date / Time in Mission"),
    "Client Limits": i18n._("Client Limits"),
    # the ScheduleInfo element's field and its day grid are ONE card: the tooltip sentence names the
    # schedule and the grid is what the card draws, so both labels are carried by the card's heading.
    "This server runs on the following schedule:": i18n._("Schedule"),
    "🇲|🇹|🇼|🇹|🇫|🇸|🇸": i18n._("Schedule"),
}

#: embed field labels the tab deliberately does NOT show, each with the reason a reviewer can check.
#: Every literal name in the builder must appear in ONE of the two maps — that is the drift guard.
#: The two maps are the WHOLE list: a field the tab shows belongs in coverage, so an omission left
#: here after the tab grew the fact would make this declaration lie while the parity test still
#: passed (it compares the union of both).
EMBED_FIELDS_NOT_COVERED: dict[str, str] = {
    "_ _": "the Ruler/blank spacer fields every element appends — layout, not a fact",
}


def embed_field_selection(source: str | None = None) -> tuple[tuple[str, ...], int]:
    """``(literal field labels, count of dynamically-named add_field calls)`` for the embed builder.

    The labels are the ``add_field(name='…')`` string literals of ``plugins/mission/status.py``, in
    source order and deduplicated. The count names the calls whose name is an EXPRESSION (the
    extensions list and the schedule ruler build their names at runtime): their labels are not
    visible to a static read, which is exactly one of the things the parity test states it does NOT
    cover. Raises ``FileNotFoundError`` if the builder moved — a silent empty set would pass a
    subset test for the wrong reason.
    """
    text = source if source is not None else EMBED_BUILDER_PATH.read_text(encoding="utf-8")
    labels: list[str] = []
    dynamic = 0
    for match in _ADD_FIELD.finditer(text):
        raw = match.group("name")
        labels.append(raw[1:-1])
    for call in re.finditer(r"add_field\(", text):
        window = text[call.end():call.end() + 60]
        if not re.match(r"\s*name\s*=\s*['\"]", window):
            dynamic += 1
    seen: dict[str, None] = {}
    for label in labels:
        seen.setdefault(label, None)
    return tuple(seen), dynamic

#: THE MISSION-DOWNLOAD route — a literal TEMPLATE path with the server's own ``{name:path}`` prefix
#: (so a name containing ``/`` still resolves, exactly as the page route does) plus one fixed suffix.
#: It answers GET, renders no chrome, and is registered BEFORE the page route so the suffix is not
#: swallowed by the greedy ``{name:path}`` of ``GET /fleet/{name}``. The MISSION is a QUERY
#: parameter (an index or a name, never a path), so nothing a request states can become a directory.
MISSIONS_DOWNLOAD_PATH = "/fleet/{name:path}/missions/download"

#: HOW MUCH OF A MISSION THIS CONSOLE WILL HAND OVER IN ONE RESPONSE. The rule: a mission AT OR
#: BELOW this size is served whole; one ABOVE it is REFUSED with its own sentence and served not at
#: all — never a truncated ``.miz`` that downloads like a complete one. 100 MiB is the SAME cap the
#: mission-file action declares for an UPLOAD (``plugins/mission/actions.py``), so a mission this
#: console accepted can always be handed back.
MISSIONS_DOWNLOAD_MAX_BYTES = 100 * 1024 * 1024

#: the content type of a served mission — a ``.miz`` is a binary archive.
MISSIONS_DOWNLOAD_MEDIA_TYPE = "application/octet-stream"

#: anything that is not a safe filename character, for the Content-Disposition header (config data
#: must not shape a header, even a name the action already validated).
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]+")

#: the shape of a file-identity token this route could itself have emitted (:func:`identity_token`):
#: a decimal integer or float, of ANY length — a POSIX inode above 2**53 is accepted and compared as
#: the exact string it was, never parsed into a float that would lose its low bits.
_IDENTITY_TOKEN = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\Z")


def _clean_word(value, limit: int = 40) -> str:
    """*value* as a control-free, trimmed, capped word — the same cleaning the dashboard applies."""
    if value is None:
        return ""
    text = str(value)
    cleaned = "".join(char for char in text if not unicodedata.category(char).startswith("C"))
    return cleaned.strip()[:limit]


def music_service():
    """The process's ``MusicService``, or ``None`` when the plugin is not enabled in this process.

    Function-local import for the reason the mods page states: the service module pulls the bot's
    audio, HTTP and database stack, and a page that could not import it must still serve every other
    tab — it simply offers no music tab.
    """
    try:
        from core.services.registry import ServiceRegistry
        from services.music import MusicService

        return ServiceRegistry.get(MusicService)
    except Exception:  # noqa: BLE001 - a service that cannot be reached offers no tab
        log.debug("Server page: the music service is not available in this process.")
        return None


def music_radios_declared(server) -> dict:
    """The radio blocks ``config/services/music.yaml`` states for *server*, read MASTER-SIDE.

    Through the service's own ``radios_declared`` (i.e. its ``get_config(server)``, with the server's
    block merged over ``DEFAULT``), so the tab is drawn on what the FILE says and never on what a node
    answers. A service that cannot answer, a server it does not know or a file without ``radios:``
    all yield ``{}`` — the tab is not offered rather than drawn empty.
    """
    service = music_service()
    if service is None:
        return {}
    try:
        return dict(service.radios_declared(server) or {})
    except Exception:  # noqa: BLE001 - a config the service cannot read offers no tab
        log.warning("Server page: the music configuration could not be read.", exc_info=True)
        return {}


def music_tab_gate(server) -> tuple[bool, str]:
    """``(offered, reason)`` for the Music tab of *server* — THE ONE predicate of the two facts.

    The tab is offered exactly when BOTH hold: the music plugin's read action is registered in this
    process (``action_available`` — an installation without the plugin draws no tab) AND
    ``config/services/music.yaml`` states at least one radio for this server
    (:func:`music_radios_declared`). The reason is the sentence a refused request reads, so the strip
    and the refusal are one decision and not two spellings of a rule.
    """
    if not action_available(MUSIC_READ_ACTION):
        return False, MUSIC_NO_ACTIONS
    if not music_radios_declared(server):
        return False, MUSIC_NO_RADIOS
    return True, ""


def music_request_refused(reason: str) -> HTTPException:
    """The refusal a request for the Music tab this server may not show gets (``403``).

    Not an authorization failure: the page's own scoped resolution already decided WHO may open the
    server. The tab's facts are missing instead — the plugin is not loaded, or the file configures no
    radio for this server — so the refusal carries the gate's OWN sentence rather than a capability
    requirement, and the request is refused rather than served as an empty shell.
    """
    return HTTPException(status_code=403, detail=reason or MUSIC_NO_RADIOS)


def chat_tab_gate(server) -> bool:
    """Whether the Chat tab is offered for *server* — ONE fact: the mission plugin is registered.

    The writer (``plugins.mission.chatlog``) and the ``message_server`` action both live in the
    mission plugin, so the tab is offered on the SAME registration check the Music tab uses
    (``action_available``): an installation without the plugin draws no tab and its crafted
    ``?tab=chat`` is refused.
    """
    return action_available(CHAT_READ_ACTION)


def chat_request_refused() -> HTTPException:
    """The refusal a request for the Chat tab gets while the mission plugin is not registered."""
    return HTTPException(status_code=403, detail=CHAT_REFUSED_SENTENCE)


def music_page_module():
    """The music area's own page module — the ONE home of the editor's URL and of its capability.

    Imported function-locally so this page module keeps importing without it (a music area that
    cannot be imported costs the tab's LINK, never the server page), and so the two modules cannot
    form an import cycle over the tab key.
    """
    from . import music as music_page

    return music_page


def music_playlist_url(name: str) -> str:
    """The URL of the playlist EDITOR for *name*, built by the music area's OWN encoder.

    A playlist name is operator text and may hold a space, ``&`` or ``/``; the music module encodes it
    as ONE path segment, which is what makes the link open the playlist it names.
    """
    return music_page_module().playlist_url(readmodels.text(name))


def music_view_allowed(roles) -> bool:
    """Whether a viewer holding *roles* may open a playlist's editor — the music area's ``music.view``.

    The tab's LINK is offered on it, because the editor is a page of the music area: a viewer who may
    read this server's radios has no reason to be handed a link their own capability refuses.
    """
    return permissions.allows(music_page_module().CAPABILITY_VIEW, roles or ())


def music_vocabulary() -> dict[str, tuple]:
    """The value sets the radio forms offer, read from the music plugin's own action module.

    ONE home: the sets the action validates against are the sets the form draws, so a modulation or a
    mode the action refuses can never be offered. Empty values when the plugin cannot be imported —
    the card then draws no pick rather than a list the action would refuse.

    THE IMPORT IS A CACHE HIT WHERE IT RUNS: this function is only reached for a tab the gate already
    offered, and :func:`music_tab_gate`'s first fact is ``action_available(get_music_radios)`` —
    discovery has imported this module, so its decorators have already run and nothing is registered
    while the page renders.
    """
    try:
        from plugins.music import actions as music_actions
    except Exception:  # noqa: BLE001 - an unimportable plugin offers no picks
        log.warning("Server page: the music vocabulary could not be read.", exc_info=True)
        return {"controls": (), "modes": (), "modulations": (), "coalitions": ()}
    return {"controls": tuple(music_actions.CONTROLS), "modes": tuple(music_actions.MODES),
            "modulations": tuple(music_actions.MODULATIONS),
            "coalitions": tuple(music_actions.COALITIONS)}


def normalise_tab(value) -> str:
    """The tab key in force: one of :data:`TAB_ORDER`, else :data:`DEFAULT_TAB`. Nothing else passes."""
    key = _clean_word(value).lower()
    return key if key in TAB_ORDER else DEFAULT_TAB


def tabs_for(roles, *, manager: bool = False, config_manager: bool = False,
             debug_plugin: bool = False, scheduler_view: bool = False,
             music: bool = False, chat: bool = False) -> tuple[str, ...]:
    """The tabs a viewer holding *roles* (and, for a manager, the SCOPE) may be offered — and RENDER.

    ONE answer for the strip and for the tab in force: ``missions`` is offered exactly when
    ``missions.view`` allows it, ``scheduler`` exactly when :func:`settings.scheduler_access` says
    this identity may READ this server (``scheduler_view``), ``mods`` exactly when the mods page
    module's ``mods.view`` allows it, ``log`` exactly when ``logs.view`` (the cluster log panel's own,
    ``Admin`` only) allows it, ``events`` exactly when ``logs.view`` allows it AND the ``debug``
    plugin is active for the server (``debug_plugin``), ``music`` exactly when its own gate says so
    (``music``, from :func:`music_tab_gate` — the action is registered AND the file configures a radio
    for this server), and ``configuration`` exactly when
    ``servers.config`` allows it — the SAME predicates the route's refusal reads, so a link and the
    refusal cannot disagree. ``overview``, ``players`` and ``statistics`` carry no gate of their own:
    they are read-only views of the server this page already resolved inside the caller's scope.

    THREE manager facts, because the gated tabs declare DIFFERENT scope rules: ``missions.view`` and
    ``mods.view`` carry the server page's own scope grant and admit any manager of a server
    (``manager``, the general fact from ``permissions.manages_console``), while ``servers.config``
    admits only a restricted-scope viewer WITHOUT a cluster role (``config_manager`` — a server's
    config carries secrets, so a cluster role is never a "manager ONLY"), and ``scheduler.view`` is
    per SERVER (``scheduler_view``, from the one access function, because a DCS Admin's read is
    narrowed by ``managed_by`` while a manager's is narrowed to an allow-list). Keeping them separate
    is what stops one tab's rule from widening the other's. ``logs.view`` carries NO scope grant, so
    the log and events tabs are offered on the ROLE alone.
    """
    tabs: list[str] = []
    for key in OPTIONAL_TAB_ORDER:
        if key == MISSIONS_TAB:
            if permissions.allows(MISSIONS_CAPABILITY, roles or (), manager=manager):
                tabs.append(key)
            continue
        if key == SCHEDULER_TAB:
            # THE SCHEDULER'S OWN per-server decision, computed once by ``scheduler_access`` — a
            # viewer who cannot read this server's plan gets no tab (and the crafted request below
            # is refused with the same requirement).
            if scheduler_view:
                tabs.append(key)
            continue
        if key == MODS_TAB:
            # the mods page module's OWN gate: ``mods.view`` carries a scope grant, so a manager of
            # this very server is offered the tab too
            if permissions.allows(MODS_VIEW_CAPABILITY, roles or (), manager=manager):
                tabs.append(key)
            continue
        if key == MUSIC_TAB:
            # THE MUSIC TAB'S OWN two-fact decision, computed once by ``music_tab_gate``: a server
            # the file configures no radio for gets no tab, and the crafted request below meets the
            # same answer with the gate's own sentence.
            if music:
                tabs.append(key)
            continue
        if key == CHAT_TAB:
            # THE CHAT TAB'S ONE FACT, computed once by ``chat_tab_gate``: the mission plugin is
            # registered, so the history file has a writer and the composer has an action. The tab's
            # ONE capability is the message write's (``servers.message``) — who may send may read.
            if chat and permissions.allows(actions_page.SERVER_MESSAGE_CAPABILITY, roles or ()):
                tabs.append(key)
            continue
        if key in (LOG_TAB, EVENTS_TAB):
            # both log-family tabs need the log panel's own capability; ``events`` ADDITIONALLY needs
            # the debug plugin active — a tab that could never serve is never drawn.
            if not permissions.allows(LOG_READ_CAPABILITY, roles or ()):
                continue
            if key == EVENTS_TAB and not debug_plugin:
                continue
            tabs.append(key)
            continue
        tabs.append(key)
    if permissions.allows(CONFIG_CAPABILITY, roles or (), manager=config_manager):
        tabs.append(CONFIG_TAB)
    return tuple(tabs)


def config_request_refused() -> HTTPException:
    """The refusal a request for the Configuration tab without the capability gets (``403``).

    The console's own 403 shape (a page for a browser, JSON for an API caller, decided once by the
    shell's handler factory). Raised by the *handler* because the page route itself is reachable —
    the tab is not a separate route — so its detail names the same requirement the gate would.
    """
    requirement = permissions.requirement_text(CONFIG_CAPABILITY)
    return HTTPException(status_code=403,
                         detail=f"Not authorized (needs one of: {requirement}).")


def tab_request_refused(tab: str) -> HTTPException:
    """The refusal a request for a GATED tab this viewer may not open gets — naming that tab's rule.

    ONLY a gated tab (``missions`` / ``scheduler`` / ``mods`` / ``log`` / ``events`` /
    ``configuration``) can reach here: every other tab is offered to any viewer of the page. The
    requirement text is the refused tab's OWN capability, so the sentence a person reads names the
    right rule — a crafted ``?tab=log`` answers the log requirement (``logs.view``, Admin-only),
    never the missions' or the configuration's, and a crafted ``?tab=scheduler`` answers
    ``settings.view``.
    """
    capability = {CONFIG_TAB: CONFIG_CAPABILITY, MISSIONS_TAB: MISSIONS_CAPABILITY,
                  SCHEDULER_TAB: SCHEDULER_CAPABILITY,
                  MODS_TAB: MODS_VIEW_CAPABILITY,
                  CHAT_TAB: actions_page.SERVER_MESSAGE_CAPABILITY,
                  LOG_TAB: LOG_READ_CAPABILITY, EVENTS_TAB: LOG_READ_CAPABILITY}.get(
        tab, MISSIONS_CAPABILITY)
    requirement = permissions.requirement_text(capability)
    return HTTPException(status_code=403,
                         detail=f"Not authorized (needs one of: {requirement}).")


def scheduler_write_refused() -> HTTPException:
    """The refusal a request for the Scheduler WIZARD without ``scheduler.write`` gets (``403``).

    The steps are GET forms, but they exist to carry a save: a viewer who may read a plan and not
    write it gets the plan and no wizard — never read-only controls.
    """
    requirement = permissions.requirement_text(SCHEDULER_WRITE_CAPABILITY)
    return HTTPException(status_code=403,
                         detail=f"Not authorized (needs one of: {requirement}).")


def events_request_refused() -> HTTPException:
    """The refusal a request for the Events tab gets while the ``debug`` plugin is not active (403).

    The viewer may hold ``logs.view`` — this is NOT an authorization failure — but the tab's file is
    written by the debug plugin's DCS-side ``log.set_output('events', …)``, so with the plugin off
    there is nothing to serve and the tab is not offered at all. Refused rather than served: a dead
    tab is exactly what is forbidden.
    """
    return HTTPException(status_code=403, detail=EVENTS_REFUSED_SENTENCE)


def config_manager(request: Request) -> bool:
    """Whether this request is a MANAGER for the CONFIGURATION tab: a restricted scope, NO cluster role.

    The config capability's scope grant is for the identity whose access is the ``managed_by`` scope
    ALONE. A cluster role (``Admin`` / ``DCS Admin``, :data:`..scope.CLUSTER_ROLES`) is never a
    "manager ONLY": a DCS Admin reaches the console through its ROLE (which does not include
    ``servers.config``), so a DCS Admin that also declares a scope is NOT offered the tab — the same
    rule the write action applies. Using ``manages_console`` alone would count that account as a
    manager, which is right for the server/player rows but wrong for the config tab.

    Read from the SAME predicates the gate and the action use (``permissions.manages_console`` and
    ``permissions.role_names_for``), so the tab, the request refusal and the action cannot disagree.
    """
    if not permissions.manages_console(request):
        return False
    return not (set(CLUSTER_ROLES) & permissions.role_names_for(request))


def tab_views(server_name: str, tab: str, allowed: tuple[str, ...]) -> list[dict]:
    """The tab strip as data: key, label, whether active, and the link it renders.

    Built from the tabs this viewer may be offered (:func:`tabs_for`), so a tab they may not open is
    not in the strip and cannot be discovered by reading the markup either. Each link is built by the
    ONE encoder (:func:`~..readmodels.servers.server_url`), so a name with a space, ``&`` or ``#``
    opens the right tab instead of truncating the path.
    """
    return [{"key": key, "label": TAB_LABELS[key], "active": key == tab,
             "link": server_url(server_name, tab=key)}
            for key in allowed]


# ---------------------------------------------------------------------------------------------
# the read data of the four non-config tabs — smaller than the Configuration tab on purpose;
# every figure comes from an existing read model, nothing is invented here.
# ---------------------------------------------------------------------------------------------


def capabilities() -> dict[str, str]:
    """The capability declaration for the paths this module registers, plus the two tab capabilities.

    ``servers.config`` (the READ) is declared ``("Admin",)`` WITH a scope grant: an Admin reads
    everything, and a MANAGER (an identity whose scope holds a server's ``managed_by``) may open the
    tab for THEIR servers — with the denied rows (``core.server_config``) omitted. A DCS
    Admin gets no capability: ``allows`` is satisfied by the ``Admin`` role OR by a managing scope,
    and a DCS Admin's ``Scope.cluster`` is a ROLE's scope, never a managing one.

    ``missions.view`` carries the SAME read roles as the server page PLUS a scope grant, so a hoster
    sees the missions of their own servers. It also gates the mission-download route, declared here
    for ``MISSIONS_DOWNLOAD_PATH`` — the ONE predicate the tab link, the tab request and the
    download route all read.

    THE LOG TAB is gated by the CLUSTER LOG PANEL's own ``logs.view`` (declared by ``pages/logs``,
    ``Admin`` only, no scope grant) — reused here rather than re-spelled, and declared for
    ``LOG_WINDOW_PATH`` (the tab's own window route), so the tab link, the ``?tab=log`` refusal and
    the window route read ONE predicate. No new capability is invented.
    """
    permissions.declare_capability(CONFIG_CAPABILITY, CONFIG_ROLES, scope_grants=True)
    permissions.declare_capability(MISSIONS_CAPABILITY, MISSIONS_ROLES, scope_grants=True)
    logs_page.declare()
    music_page_module().declare()
    return {SERVER_DETAIL_PATH: SERVER_DETAIL_CAPABILITY,
            MISSIONS_DOWNLOAD_PATH: MISSIONS_CAPABILITY,
            LOG_WINDOW_PATH: LOG_READ_CAPABILITY,
            LOG_DOWNLOAD_PATH: LOG_READ_CAPABILITY,
            # THE MUSIC TAB'S TWO LIVE DOORS carry the MUSIC AREA's own read capability, not the
            # page's: the stream outlives the render that resolved the server, so it re-checks the
            # capability a playlist editor is opened on AND the server's own scope, in the route.
            MUSIC_TAB_STREAM_PATH: music_page_module().CAPABILITY_VIEW,
            MUSIC_TAB_FRAGMENTS_PATH: music_page_module().CAPABILITY_VIEW,
            # THE CHAT WINDOW is the tab's own read of the same file, gated by the SAME capability
            # the composer's write takes (``servers.message``): who may send may read.
            CHAT_STREAM_PATH: actions_page.SERVER_MESSAGE_CAPABILITY,
            # THE STATUS POLL is a READ of the server page's own data (the status the page head and
            # the Overview card render), so it carries the PAGE's capability and its scope — the same
            # predicate the page route is gated with, never a new one.
            SERVER_STATUS_PATH: SERVER_DETAIL_CAPABILITY,
            # THE PRESET PICTURE is a read of the server's own weather (the cloud preset the card
            # shows), so it carries the SAME predicate for the same reason — a caller who may not
            # open the page may not read its server's picture either.
            PRESET_IMAGE_PATH: SERVER_DETAIL_CAPABILITY,
            # THE MISSION-WEATHER READ is a read of the server's own mission (the launch dialog's
            # prefill), so it carries the SAME predicate for the same reason — a caller who may not
            # open the page may not read its server's mission either.
            MISSION_WEATHER_PATH: SERVER_DETAIL_CAPABILITY,
            # THE SCHEDULER PANEL'S COMPLETION HINTS are a READ of the scheduler's SCHEMA, drawn for
            # whoever the panel is drawn for: the scheduler area's own view capability, with its
            # scope resolved in the route.
            SCHEDULER_HINTS_PATH: settings_page.SCHEDULER_VIEW_CAPABILITY}


def nav_items():
    """No sidebar entry: the per-server page is reached from a Server row, not from the nav.

    (A config page carries no separate nav link, so the sidebar is identical for an Admin and a DCS
    Admin, and this page adds no item.)
    """
    return ()


def mission_download_path(server_name: str) -> str:
    """The URL of *server_name*'s mission download BASE — the name as ONE percent-encoded segment.

    The MISSION rides in a QUERY parameter (``?mission=<index|name>``), never in the path: this
    console never builds a filesystem path from request data, so there is nothing a request can turn
    into a directory component. A name carrying a ``/`` is encoded here (``%2F``) and decoded again by
    the route's ``{name:path}`` parameter, exactly as the page URL is.
    """
    return mount.url(f"/fleet/{quote(readmodels.text(server_name), safe='')}/missions/download")


def mission_rows(data: dict, server_name: str) -> list[dict]:
    """The rows the Missions tab renders, from the ``get_mission_list`` action's ``data``.

    ONE row per LOGICAL mission — the action already resolves the newest physical copy (primary /
    ``.dcssb`` / ``*.orig``) and names it once, so a mission that exists as two files is ONE row. Each
    row carries the ``index`` (every write posts it; it is NO LONGER rendered as a ``#N`` label), the
    logical name, the missions-directory-relative ``path`` (NEVER an absolute server path), the copy
    ``kind`` (kept in the data for the read model, NOT rendered — the ``primary`` / ``secondary`` /
    ``orig`` tag was dropped), whether it is the loaded mission (``current``) and whether it is the
    START one (``active`` — the row ``listStartIndex`` names, a DIFFERENT fact the tab marks with the
    ``START`` tag while ``current`` gets the live dot), and the download link (the mission as a
    1-based index — never a path).
    """
    base = mission_download_path(server_name)
    rows: list[dict] = []
    for entry in data.get("missions") or []:
        if not isinstance(entry, dict):
            continue
        index = entry.get("index")
        rows.append({
            "index": index,
            "name": readmodels.text(entry.get("name")),
            "path": readmodels.text(entry.get("path")),
            "copy": readmodels.text(entry.get("copy")),
            "current": bool(entry.get("current")),
            "active": bool(entry.get("active")),
            "resolved": bool(entry.get("resolved", True)),
            "download": f"{base}?mission={quote(str(index), safe='')}",
        })
    return rows


#: THE MISSIONS TAB'S NAME FILTER — the request field, and the console's own spelling for it (the
#: players roster, the audit trail and the chat tab all read ``?q=``). A GET: the rows are filtered
#: BEFORE they are rendered, so the "All" box, the count and the removal selection can only ever name
#: rows that are on screen — with JavaScript off as well.
MISSIONS_FILTER_FIELD = "q"


def mission_filter_text(value) -> str:
    """The Missions tab's filter as it may be echoed and matched: the shared query cleaning.

    Control characters are dropped and the text is trimmed and capped (``views.MAX_QUERY_LENGTH``),
    the same cleaning the players search applies to ``?q=``. A hostile or absurd value therefore
    reaches neither the match nor the input's echoed value.
    """
    return view_model.normalise_query(value)


def filter_mission_rows(rows: list[dict], query: str) -> list[dict]:
    """The rows whose LOGICAL NAME or missions-directory-relative PATH contains *query*.

    Case-insensitive substring. A blank query keeps every row, so the unfiltered list is the filter's
    own degenerate case and never a second render path. The PATH is matched as well as the name, so a
    mission is reachable by the words its row shows even where the two differ (a ``.dcssb`` copy, a
    ``.orig`` twin, a subdirectory) — and a match on the name alone would hide half of what the
    operator can see.
    """
    wanted = (query or "").casefold()
    if not wanted:
        return list(rows)
    return [row for row in rows
            if wanted in row["name"].casefold() or wanted in row["path"].casefold()]


def add_mission_download_route(router: APIRouter) -> APIRouter:
    """Add THE mission-download route (``GET``) — one row's own READ control.

    A GET and only a GET: nothing changes, so there is no CSRF dependency. It hands over ONE
    mission's bytes, on demand, through the ``download_mission`` READ action — the console never
    opens a file, resolves a ``.dcssb`` copy or reads ``missionList`` itself. The MISSION is an
    index or a name (a query parameter, never a path): the action resolves and validates it, so a
    request that tries to name a PATH simply resolves to nothing.

    THE FAILURES ARE EACH THEIR OWN SENTENCE, never a zero-byte download:

    * no mission stated, or a mission the action cannot resolve (unknown name, server the caller
      cannot reach) — a 4xx with the action's own sentence, or "required" for an empty request;
    * a NON-POSITIVE numeric index (``?mission=0``) — a 404 saying plainly that the console's mission
      indexes are 1-based, never "mission '0' not found" (which does not say why);
    * anything else the action raises, and a result that carries NO bytes — an empty payload
      included — 502;
    * a mission above :data:`MISSIONS_DOWNLOAD_MAX_BYTES` — 413, naming the size and the limit.

    A SERVER WHOSE NAME ITSELF ENDS IN ``/missions/download`` cannot be swallowed by this route: its
    own page URL carries the SAME shape as a download URL for a shorter server, so a request that
    states NO mission is first checked against the LONGER name (``<name>/missions/download``) through
    the SAME scoped lookup the page uses; when that is a server the caller can see, ITS PAGE is
    rendered — the download route must never make a server's page unreachable.
    """
    @router.get(MISSIONS_DOWNLOAD_PATH, name="mission-download")
    async def mission_download(request: Request, name: str, mission: str = "") -> Response:
        requested = readmodels.text(name)
        raw = readmodels.text(mission)
        if not raw:
            # No mission stated: this path may BE a server's own page. Guard the name — resolve the
            # LONGER name (the fixed suffix belongs to it) and, when it is a visible server, render
            # its page. Otherwise the missing mission is the honest answer.
            colliding = f"{requested}/missions/download"
            if dashboard_page.server_named(request, colliding) is not None:
                return await _render_server_detail(request, colliding)
            return _refuse(400, "A mission index or name is required to download a mission.")
        if raw.isdigit() and int(raw) < 1:
            # The console's mission indexes are 1-BASED (the number its tab shows and its row links
            # post), so index 0 — or anything below it — names nothing. Refused in plain words via
            # the ONE sentence every console surface uses, never resolved as if it were a mission
            # ("Mission '0' not found"), which does not say WHY 0 cannot be one.
            return _refuse(404, actions_page.mission_index_required(raw))
        # an INDEX (all digits) or a NAME — never a path. A path resolves to nothing in the action,
        # which is the honest answer.
        target = int(raw) if raw.isdigit() else raw
        result = await actions_page.download_mission(request, requested, target)
        if result is None:  # pragma: no cover - the access gate refuses an unresolved identity
            return _refuse(403, "Not authorized.")
        if not bool(getattr(result, "success", False)):
            message = readmodels.text(getattr(result, "message", "")) or "The mission could not be read."
            status = 404 if "not found" in message.lower() else 502
            return _refuse(status, message)
        content = getattr(result, "content", None)
        if not isinstance(content, (bytes, bytearray)) or not len(content):
            # NO usable bytes: a non-bytes value (an agent's failure code) AND a zero-byte payload
            # are the same answer — a successful read of an EMPTY file must never become a
            # zero-byte 200 that downloads like a real mission.
            filename = readmodels.text(getattr(result, "filename", "")) or requested
            return _refuse(502, f"Mission '{filename}' answered with no file content.")
        payload = bytes(content)
        if len(payload) > MISSIONS_DOWNLOAD_MAX_BYTES:
            filename = readmodels.text(getattr(result, "filename", "")) or requested
            return _refuse(413, f"Mission '{filename}' is {len(payload)} bytes, above the "
                                f"{MISSIONS_DOWNLOAD_MAX_BYTES}-byte limit this console hands over "
                                f"in one download.")
        filename = _safe_filename(getattr(result, "filename", "") or "mission.miz")
        return Response(content=payload, media_type=MISSIONS_DOWNLOAD_MEDIA_TYPE,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    return router


def _refuse(status_code: int, sentence: str) -> PlainTextResponse:
    """The honest refusal a download answers with: ONE sentence in plain text, never an empty file.

    Modeled on the node-log route's own refusal: a ``PlainTextResponse`` and NOT an
    ``HTTPException``, whose rendered page would talk about AUTHORIZATION (false for a mission that
    simply is not there). A download has no page to render its failure into, so the sentence IS the
    answer — and a zero-byte 200 that downloads like an empty mission is exactly what is
    forbidden.
    """
    log.info("Mission download answered %d: %s", status_code, sentence)
    return PlainTextResponse(sentence + "\n", status_code=status_code)


def _safe_filename(name: str) -> str:
    """A logical ``.miz`` name as a SAFE download filename: config data must not shape a header."""
    cleaned = _UNSAFE_FILENAME.sub("_", readmodels.text(name)).strip("._")
    return cleaned or "mission.miz"


# ---------------------------------------------------------------------------------- the Log tab
# The server's OWN DCS log, read as a BOUNDED WINDOW (never the whole file) and followed only while
# the tab is open. The bytes come from the node read path's WINDOWED sibling
# (``Node.read_file_window`` — a local ``seek`` on the master, the same one-shot drop-box row to an
# agent); everything below turns a window into COMPLETE lines and the cursors the browser follows.
# The pure half (path resolution, line format, window splitting) lives in
# ``readmodels/dcslog.py``; the RPC lives here because a read model must not await.

def log_window_path(server_name: str) -> str:
    """The URL of *server_name*'s log-window endpoint — the name as ONE percent-encoded segment."""
    return mount.url(f"/fleet/{quote(readmodels.text(server_name), safe='')}/log/window")


def server_status_path(server_name: str) -> str:
    """The URL of *server_name*'s status endpoint — the name as ONE percent-encoded segment."""
    return mount.url(f"/fleet/{quote(readmodels.text(server_name), safe='')}/status")


class _LogUnavailable(Exception):
    """A log the console cannot read, carrying the ONE honest sentence to render.

    ``msgid`` is the ``i18n._``-marked English TEMPLATE and ``params`` its operator data (a node name,
    a path, an error type) — carried APART so the sentence can be translated first and the data
    interpolated after (the log-window route renders it for the request's language through ``say``;
    the JavaScript only shows the result). ``sentence`` is the English rendering, for the callers that
    need a plain string (the tab's own initial render, a download refusal).

    ``pending`` says the file simply IS NOT THERE YET (a server that is still starting writes no
    ``dcs.log`` until it boots). That is a NORMAL state, not a failure: the tab must keep polling at
    the normal cadence so the log appears on its own, and only a GENUINE failure (a node that is
    unreachable, a permission error, a timeout, a bad answer) drives the follower's backoff.
    """

    def __init__(self, msgid: str, *, params=None, pending: bool = False):
        self.msgid = msgid
        self.params = dict(params or {})
        self.pending = pending
        try:
            self.sentence = msgid.format(**self.params)
        except (KeyError, IndexError, ValueError):  # pragma: no cover - msgid is source, not data
            self.sentence = msgid
        super().__init__(self.sentence)


#: the sentence for a node the cluster cannot reach — the same answer for offline and unknown. A
#: TRANSLATABLE TEMPLATE: the sentence is translated first, the node name interpolated after, so the
#: operator's own node name stays verbatim.
NODE_OFFLINE_SENTENCE = i18n._("Node '{node}' is offline or unknown, so its log cannot be read "
                               "from this console.")

#: the read failures — each its own TRANSLATABLE TEMPLATE, ``{node}``/``{error}`` filled in after the
#: sentence is translated (see :class:`_LogUnavailable`).
NODE_PERMISSION_SENTENCE = i18n._("Node '{node}' cannot read this server's log file "
                                  "(permission denied).")
NODE_TIMEOUT_SENTENCE = i18n._("Node '{node}' did not answer in time, so the log was not read.")
NODE_HANDOVER_SENTENCE = i18n._("Node '{node}' could not hand over the log ({error}).")
NODE_FAILURE_SENTENCE = i18n._("Node '{node}' answered with a failure code instead of the log.")

#: the artifacts-listing failures (the download list beside the log) — TRANSLATABLE TEMPLATES too.
ARTIFACTS_NO_DIR_SENTENCE = i18n._("No log directory yet for this server (looked for '{directory}' "
                                   "on node '{node}').")
ARTIFACTS_PERMISSION_SENTENCE = i18n._("Node '{node}' cannot list this server's log directory "
                                       "(permission denied).")
ARTIFACTS_TIMEOUT_SENTENCE = i18n._("Node '{node}' did not answer in time, so the log files were "
                                    "not listed.")
ARTIFACTS_FAILURE_SENTENCE = i18n._("Node '{node}' could not list the log files ({error}).")


def _node_offline_sentence(node_name: str) -> str:
    """The sentence for a node the cluster cannot reach — the same answer for offline and unknown."""
    return NODE_OFFLINE_SENTENCE.format(node=node_name)


def _reachable_log_node(request: Request, server):
    """The node *server* runs on, resolved through the SCOPED source — or ``None`` when unreachable.

    Reads the SAME scoped source the rows render from, so a node the caller cannot see is not
    resolvable here either, and treats an entry that is ``None`` as OFFLINE — exactly as the Nodes
    page does. A server whose node name is simply absent from the mapping falls back to the server's
    own node object (there is no reason to refuse a log the server itself could hand over).
    """
    name = readmodels.text(attr(attr(server, "node", None), "name", None))
    entries = getattr(dashboard_page.request_source(request), "nodes", None)
    if isinstance(entries, dict) and name:
        if name in entries:
            return entries.get(name)
        wanted = name.casefold()
        for key, entry in entries.items():
            if readmodels.text(key).casefold() == wanted:
                return entry
        return attr(server, "node", None)
    return attr(server, "node", None)


async def _read_window(node, path: str, node_name: str, *, offset=None,
                       behind=None) -> tuple[bytes, int, int | float]:
    """One window read through the node: ``(bytes, size, identity)``; every failure is ITS OWN sentence."""
    try:
        raw, size, identity = await node.read_file_window(path, length=dcs_log.WINDOW_BYTES,
                                                          offset=offset, behind=behind)
    except FileNotFoundError:
        # THE FILE IS NOT THERE YET (a server that is still starting writes no ``dcs.log``): a NORMAL
        # state, not a failure — marked ``pending`` so the follower keeps polling at the normal
        # cadence instead of backing off, and the log appears on its own.
        raise _LogUnavailable(dcs_log.MISSING_SENTENCE,
                              params={"path": path, "node": node_name}, pending=True)
    except PermissionError:
        raise _LogUnavailable(NODE_PERMISSION_SENTENCE, params={"node": node_name})
    except (TimeoutError, asyncio.TimeoutError):
        raise _LogUnavailable(NODE_TIMEOUT_SENTENCE, params={"node": node_name})
    except Exception as ex:  # noqa: BLE001 - every transport failure is an honest sentence
        log.warning("Server log window: node '%s' raised %s", node_name, type(ex).__name__,
                    exc_info=True)
        raise _LogUnavailable(NODE_HANDOVER_SENTENCE,
                              params={"node": node_name, "error": type(ex).__name__})
    if (not isinstance(raw, (bytes, bytearray)) or not isinstance(size, int)
            or not isinstance(identity, (int, float))):
        raise _LogUnavailable(NODE_FAILURE_SENTENCE, params={"node": node_name})
    return bytes(raw), size, identity


def _end_of(lines, fallback: int) -> int:
    """The absolute offset just PAST the last complete line, or *fallback* when there is none."""
    if not lines:
        return fallback
    offset, body = lines[-1]
    return offset + len(body) + 1


def identity_token(value) -> str:
    """A file identity as the LOSSLESS STRING token that crosses JSON.

    The identity is compared EQUAL or NOT-EQUAL and never as a magnitude, so a POSIX inode above
    ``2**53`` — real on network/64-bit-inode filesystems — must not go out as a JSON NUMBER: a
    JavaScript ``JSON.parse`` turns that into a double and loses the low bits, so a value that never
    changed would come back CHANGED and announce a rotation that never happened. The value the node
    read returns is therefore stringified at this ONE boundary (the node read is Python-to-Python and
    exact); the browser treats the result as an opaque token and echoes it back unchanged, and the
    route compares tokens as STRINGS, so the round trip cannot move the value on any node.
    """
    return "" if value is None else str(value)


def _empty_message(allowed) -> str:
    """The honest sentence for a page that came back with no line: the level filter's own when a
    filter is in force, otherwise the file's own "empty" message."""
    from ..readmodels.model import LOG_EMPTY_MESSAGE, LOG_LEVEL_EMPTY_MESSAGE
    return LOG_LEVEL_EMPTY_MESSAGE if allowed else LOG_EMPTY_MESSAGE


async def _collect_back(node, path: str, node_name: str, *, behind, allowed,
                        want: int, read=None) -> dict:
    """Walk BACK through windows until *want* matching lines are collected OR the start is reached.

    *read* is the ONE window read the walk issues (``(node, path, node_name, offset=/behind=) ->
    (bytes, size, identity)``); it defaults to this module's own :func:`_read_window` (the DCS log
    tab), and a caller that reads a DIFFERENT file over the same mechanism — the node log viewer,
    whose sentences name the node's own log — passes its own so the failure it raises is the one
    that caller renders.

    A FILTERED PAGE MUST NEVER LIE BY BEING EMPTY: if the window ending at *behind*
    holds no line at the chosen level, the walk continues into OLDER windows until the page is filled
    or the beginning of the file is reached, and it REPORTS which of the two happened (``at_start``).
    Never "take the last N rows, then filter", which returns almost nothing on a DEBUG-heavy tail.

    THE WALK CARRIES THE FILE'S IDENTITY. The FIRST read's identity is remembered, and any
    later read whose identity DIFFERS — or whose ``size`` fell below the cursor — means a ROTATION (or
    a truncation) landed MID-WALK: the walk STOPS right there, the lines gathered so far (the OLD
    file's alone) are the page, and ``rotated`` says so. Two files are NEVER spliced into one page —
    the same rule the follow path's identity check enforces, applied to the page-back walk.

    Returns a state dict: the rows OLDEST FIRST, the follow ``offset`` (taken from the first — the EOF
    — read, for the tail), the older cursor ``before`` (0 when the start was reached, so the button
    can say so), ``at_start``, ``rotated``, the partial flag, the size and the identity token.
    """
    collected: list[tuple[int, "dcs_log.LogLine"]] = []
    cursor = behind
    at_start = False
    rotated = False
    offset = 0
    partial = False
    size = 0
    identity: str | None = None      # the token of the file the walk STARTED on
    read = read or _read_window
    first = True
    while True:
        raw, size, current = await read(node, path, node_name, behind=cursor)
        token = identity_token(current)
        if first:
            identity = token
        elif token != identity or size < cursor:
            # A ROTATION/TRUNCATION LANDED DURING THE WALK: end the page HERE. The lines gathered so
            # far are the PREVIOUS file's only; this read's bytes belong to the replacement and are
            # discarded, so no page can ever contain lines from two files.
            rotated = True
            break
        window_start = max(0, min(cursor, size) - len(raw))
        lines, partial = dcs_log.split_complete(raw, start=window_start,
                                                drop_leading=window_start > 0)
        if first:
            # the follow cursor only means anything for the EOF (tail) read; a page-back ignores it
            offset = _end_of(lines, window_start)
            first = False
        for off, body in reversed(lines):            # newest first WITHIN the window
            row = dcs_log.parse_line(body)
            if dcs_log.keeps(row, allowed):
                collected.append((off, row))
                if len(collected) >= want:
                    break
        if len(collected) >= want:
            break
        if window_start <= 0:                        # the start of the file: nothing older exists
            at_start = True
            break
        cursor = window_start
    collected.reverse()                              # oldest first, as the panel renders them
    rows = [row for _, row in collected]
    # a rotated walk has no older cursor to offer: continuing from it would read the REPLACEMENT file
    before = 0 if (at_start or rotated or not collected) else collected[0][0]
    return {"lines": rows, "offset": offset, "before": before, "at_start": at_start,
            "rotated": rotated, "partial": partial, "size": size, "identity": identity}


def _follow_state(raw: bytes, offset: int, size: int, identity: int | float, allowed) -> dict:
    """FOLLOW: the complete lines appended since *offset* AT LEVEL, plus the next offset.

    Forward only — a follower never walks BACK; a new line at another level is simply not shown here
    (it is not a lie: the level filter is the reader's own choice)."""
    lines, partial = dcs_log.split_complete(raw, start=offset, drop_leading=False)
    rows = [dcs_log.parse_line(body) for _, body in lines]
    rows = [row for row in rows if dcs_log.keeps(row, allowed)]
    return {"lines": rows, "offset": _end_of(lines, offset),
            "before": lines[0][0] if lines else offset,
            "partial": partial, "size": size, "identity": identity}


def _lines_html(environment, lines) -> str:
    """The lines rendered by the SAME partial the page includes — no markup lives in Python."""
    return environment.get_template("_dcs_log_lines.html").render(lines=lines)


def _available_payload(environment, state: dict, *, reset: bool = False,
                       message: str = "") -> dict:
    """A successful window answer: the rendered lines plus the cursors and identity the browser needs.

    ``identity`` is the file's identity AT THIS READ (see :func:`core.data.impl.nodeimpl.file_identity`)
    — the value the browser echoes back as ``?identity=`` so the next follow can be told a ROTATION
    (changed identity) from an APPEND (unchanged identity), even when the new file is already bigger.
    It is carried as the LOSSLESS STRING token (:func:`identity_token`), never a JSON number, so an
    inode above ``2**53`` survives the browser's ``JSON.parse`` unchanged. ``at_start`` (a filtered
    back/tail page) says the beginning of the file was reached, so the button can say so rather than
    offer a page that would come back empty. ``message`` carries the honest sentence a filtered page
    with no matching line renders — never a blank panel.
    """
    payload = {"available": True, "message": message,
               "lines": _lines_html(environment, state["lines"]),
               "size": state.get("size", 0),
               "identity": identity_token(state.get("identity")),
               "partial": bool(state.get("partial", False))}
    if "offset" in state:
        payload["offset"] = state["offset"]
    if "before" in state:
        payload["before"] = state["before"]
    if "at_start" in state:
        payload["at_start"] = bool(state["at_start"])
    if reset:
        payload["reset"] = True
    return payload


def _unavailable_payload(sentence: str, *, pending: bool = False) -> dict:
    """The honest empty answer: ONE sentence in the console's voice — never a blank panel.

    ``pending`` marks the NORMAL "no log file yet" state (the server is still starting): the follower
    keeps its normal cadence on such an answer, where a genuine failure (an unreachable node, a
    timeout) drives the backoff. The flag is carried in the body so the client can tell the two apart.
    """
    payload = {"available": False, "message": sentence, "lines": "", "size": 0}
    if pending:
        payload["pending"] = True
    return payload


def _rendered(environment, msgid: str, **params) -> str:
    """One log-window message, rendered for THIS request's language — server-side.

    The log follower shows whatever ``message`` the JSON body carries, in the DOM, VERBATIM: it holds
    no translation logic and no per-string mechanism of its own (I18N.md, "the console's JavaScript: a
    served message map"). So the sentence is rendered on the SERVER, through the SAME guarded ``say``
    global the write dialogs render their sentence records through (``templating.SENTENCE_GLOBAL``) —
    the ONE place a translation meets its placeholders — on the request's per-language environment. An
    ``i18n._``-marked English TEMPLATE becomes the request's own language here, and the operator data
    in ``params`` (a node name, a path, an error type) is interpolated AFTER the translation, so it
    stays verbatim. A complete sentence with no data passes no ``params``. The JavaScript carries none
    of this — it only swaps the finished sentence into the DOM.
    """
    return environment.globals[SENTENCE_GLOBAL]({"msgid": msgid, "params": params})


def _byte(value) -> int | None:
    """*value* as a non-negative whole number, or ``None`` — the route's one input validator."""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _identity(value) -> str | None:
    """The client's HELD file-identity token (*value*) as a STRING, or ``None`` — the one validator.

    The browser echoes the identity it holds back as ``?identity=``; the value is compared EQUAL or
    NOT-EQUAL against the node's own token, as STRINGS, so an inode above ``2**53`` is not mangled by
    a float round trip. A value that could not have come from a prior read (not a decimal token) is
    treated as ABSENT, so a forged string is ignored and only the node's own identity decides.
    """
    if value is None:
        return None
    token = str(value).strip()
    if not _IDENTITY_TOKEN.match(token):
        return None
    return token


def debug_plugin_active(node) -> bool:
    """Whether the ``debug`` plugin is active on *node* — the console's OWN plugin-awareness.

    The SAME accessor the shell uses to discover a plugin's actions (``PluginManager(node).plugins``,
    which falls back to the node's configured plugin list): ONE spelling of "which plugins are
    loaded", never a second switch. A node that cannot answer is treated as having no debug plugin,
    so the Events tab is simply not offered (never a dead tab).
    """
    try:
        from core.plugin_manager import PluginManager
        names = list(PluginManager(node).plugins)
    except Exception:  # noqa: BLE001 - a node that cannot answer offers no plugin
        names = list(getattr(node, "plugins", None) or ())
    return "debug" in {readmodels.text(name).lower() for name in names}


def log_download_path(server_name: str) -> str:
    """The URL of *server_name*'s log-artifact download BASE — the name as ONE percent-encoded segment."""
    return mount.url(f"/fleet/{quote(readmodels.text(server_name), safe='')}/log/download")


def _human_size(size) -> str:
    """A byte count as a compact human string (``1.2 MiB``) — for the artifact listing."""
    try:
        value = float(size)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"  # pragma: no cover - unreachable, the loop returns at TiB


#: The figure the Missions tab draws under the upload card's destination sentence.
MISSIONS_DISK_LINE = i18n._("%(free)s free of %(total)s on node %(node)s")


def _missions_disk(request: Request, figure, *, node_name: str = "") -> dict | None:
    """The upload card's drive line — its own figure, or ``None`` when there is nothing to draw.

    *figure* is the ``{drive, free, total}`` ``list_missions`` measured on the node. ``None`` is
    answered for an absent or unusable figure (a node that could not measure, a total of zero), so
    the card draws no line at all instead of an invented one. ``warn`` marks a drive that cannot
    hold the largest upload the console accepts.
    """
    if not isinstance(figure, dict):
        return None
    try:
        free = int(figure.get("free") or 0)
        total = int(figure.get("total") or 0)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    return {
        "drive": readmodels.text(figure.get("drive")),
        "free": free,
        "total": total,
        "text": i18n.translate(request, MISSIONS_DISK_LINE, free=_human_size(free),
                              total=_human_size(total), node=node_name),
        "warn": free < actions_page.MISSIONS_UPLOAD_MAX_BYTES,
    }


def _human_time(mtime) -> str:
    """A Unix epoch second as ``YYYY-MM-DD HH:MM`` (UTC) — for the artifact listing."""
    try:
        from datetime import datetime, timezone
        return datetime.fromtimestamp(float(mtime), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


async def log_artifacts(node, directory: str, node_name: str, patterns) -> tuple[list[dict], dict | None]:
    """The server's log artifacts as listing ROWS — enumerated SERVER-SIDE, newest first.

    Returns ``(rows, record)``: each row carries the artifact's IDENTITY (its file name — never a
    path), its size (raw bytes and a human string) and its modification time; ``record`` is the honest
    failure sentence's ``{"msgid", "params"}`` (an ``i18n._``-marked template plus its operator data)
    a listing that could not be read renders, else ``None``. A RECORD rather than a composed string so
    the sentence is translated first and the node name / directory interpolated after, staying verbatim.
    The directory is enumerated on the node, so nothing a request states ever becomes a path — the
    download route re-resolves the row's identity against a FRESH enumeration of the same set.
    """
    try:
        entries = await node.list_files(directory, pattern=list(patterns))
    except FileNotFoundError:
        return [], {"msgid": ARTIFACTS_NO_DIR_SENTENCE,
                    "params": {"directory": directory, "node": node_name}}
    except PermissionError:
        return [], {"msgid": ARTIFACTS_PERMISSION_SENTENCE, "params": {"node": node_name}}
    except (TimeoutError, asyncio.TimeoutError):
        return [], {"msgid": ARTIFACTS_TIMEOUT_SENTENCE, "params": {"node": node_name}}
    except Exception as ex:  # noqa: BLE001 - every transport failure is an honest sentence
        log.warning("Log artifacts: node '%s' raised %s", node_name, type(ex).__name__,
                    exc_info=True)
        return [], {"msgid": ARTIFACTS_FAILURE_SENTENCE,
                    "params": {"node": node_name, "error": type(ex).__name__}}
    rows: list[dict] = []
    for path, size, mtime in entries:
        name = dcs_log.artifact_id(path)
        rows.append({"id": name, "name": name, "path": readmodels.text(path),
                     "size": int(size), "size_text": _human_size(size),
                     "mtime": _human_time(mtime)})
    return rows, None


def add_log_window_route(router: APIRouter) -> APIRouter:
    """Add THE log-window route (``GET``) — the Log / Events tab's follow / page-back endpoint.

    A GET that answers JSON: a WINDOW of the server's own log at ``?offset=`` (continue from a
    position — FOLLOW) or ``?behind=`` (read the window ending there — PAGE BACK), FILTERED by
    ``?level=`` (the SAME vocabulary the bot-log panel offers) and, for the Events tab, selected by
    ``?which=events``. A GET and only a GET: it changes nothing, so there is no CSRF dependency, and a
    POST is refused as a method the route does not answer. The gate is the cluster log panel's own
    ``logs.view`` (declared for :data:`LOG_WINDOW_PATH`), so the route is exactly as reachable as the
    tab.

    THE FILTER NEVER LIES BY BEING EMPTY: a back/tail page WALKS BACK through older windows until a
    full page is collected OR the start of the file is reached (:func:`_collect_back`), and reports
    which happened (``at_start``). A page that holds no matching line carries its own sentence.

    THE FAILURES ARE EACH THEIR OWN SENTENCE, carried in the JSON body (the tab has a panel to render
    them into): an unreachable node, no log file yet, a node that cannot read it, a node that does not
    answer, a node that answers a failure code, and the Events tab while its plugin is off.

    A NEW LOG means the view is RESET (``reset: true``) and the fresh file's tail is returned — two
    files are never spliced together silently. It is detected TWO ways: the offset no longer
    fits the file (``size < offset``, a truncation), OR the file's IDENTITY changed since the reader
    last looked (``?identity=``, a replacement) — the second catches a rotation whose replacement file
    is ALREADY BIGGER than the old offset, which a size check alone cannot see.
    """
    @router.get(LOG_WINDOW_PATH, name="server-log-window")
    async def server_log_window(request: Request, name: str, offset: str | None = None,
                                behind: str | None = None, identity: str | None = None,
                                level: str | None = None, which: str = "") -> Response:
        environment = i18n.environment_for(request)
        if not offset and not behind:
            # A server whose OWN name ends in ``/log/window`` shares this shape; with nothing stated
            # this path may BE that server's page — render it rather than a 400 nobody meant.
            colliding = f"{readmodels.text(name)}/log/window"
            if dashboard_page.server_named(request, colliding) is not None:
                return await _render_server_detail(request, colliding)
            return JSONResponse({"available": False, "lines": "", "size": 0,
                                 "message": _rendered(environment, i18n._(
                                     "An offset or a behind position is required."))},
                                status_code=400)
        server = dashboard_page.scoped_server(request, name)
        server_name = readmodels.text(attr(server, "name", None)) or name
        node_name = readmodels.text(attr(attr(server, "node", None), "name", None))
        events = readmodels.text(which) == dcs_log.EVENTS_WHICH
        node = _reachable_log_node(request, server)
        if events and not debug_plugin_active(node if node is not None else attr(server, "node", None)):
            return JSONResponse(_unavailable_payload(_rendered(environment, EVENTS_REFUSED_SENTENCE)),
                                status_code=403)
        path = dcs_log.events_log_path(server) if events else dcs_log.dcs_log_path(server)
        # THE EVENTS TAB HAS NO LEVEL FILTER: every entry the debug plugin writes is
        # DEBUG, so a filter there could only ever hide the tab's whole content. The shared vocabulary
        # is untouched — this tab simply keeps everything, whatever ``?level=`` the request carried.
        allowed = (dcs_log.LEVEL_FILTERS["all"] if events
                   else dcs_log.LEVEL_FILTERS[dashboard_page.log_level(request)])
        if node is None:
            return JSONResponse(_unavailable_payload(
                _rendered(environment, NODE_OFFLINE_SENTENCE, node=node_name)))
        try:
            if offset is not None:
                start = _byte(offset)
                if start is None:
                    return JSONResponse({"available": False, "lines": "", "size": 0,
                                         "message": _rendered(environment, i18n._(
                                             "The offset must be a non-negative whole number."))},
                                        status_code=400)
                held = _identity(identity)
                raw, size, current = await _read_window(node, path, node_name, offset=start)
                if size < start or (held is not None and identity_token(current) != held):
                    # A NEW LOG: the offset no longer fits the file (a truncation) OR the file's
                    # IDENTITY changed (a replacement — even one already bigger than the offset). Read
                    # the fresh file's tail and reset the view; never splice two files together.
                    state = await _collect_back(node, path, node_name, behind=dcs_log.BEHIND_END,
                                                allowed=allowed, want=dcs_log.TAIL_LINES)
                    message = "" if state["lines"] else _rendered(environment, _empty_message(allowed))
                    return JSONResponse(_available_payload(environment, state, reset=True,
                                                           message=message))
                return JSONResponse(_available_payload(
                    environment, _follow_state(raw, start, size, current, allowed)))
            end = _byte(behind)
            if end is None:
                return JSONResponse({"available": False, "lines": "", "size": 0,
                                     "message": _rendered(environment, i18n._(
                                         "The behind position must be a non-negative whole number."))},
                                    status_code=400)
            state = await _collect_back(node, path, node_name, behind=end, allowed=allowed,
                                        want=dcs_log.TAIL_LINES)
            if state["rotated"]:
                # A ROTATION LANDED DURING THE WALK: the page the walk gathered is the PREVIOUS
                # file's alone, and the browser resets the view and says the log restarted — two files
                # are never spliced into one page.
                return JSONResponse(_available_payload(environment, state, reset=True,
                                                       message=_rendered(environment,
                                                                         dcs_log.ROTATED_SENTENCE)))
            message = "" if state["lines"] else _rendered(environment, _empty_message(allowed))
            return JSONResponse(_available_payload(environment, state, message=message))
        except _LogUnavailable as ex:
            return JSONResponse(_unavailable_payload(_rendered(environment, ex.msgid, **ex.params),
                                                     pending=ex.pending))

    return router


async def _log_tab_context(request: Request, server, server_name: str, *,
                           which: str = "") -> dict:
    """A log tab's data: the config-driven path, the initial TAIL AT LEVEL, the cursors, the artifacts.

    A render-time read of a BOUNDED window (the last :data:`~..readmodels.dcslog.TAIL_LINES` complete
    lines AT THE CHOSEN LEVEL — the walk back fills the page rather than returning an empty one), like
    the Missions tab's render-time read, PLUS the server's log artifacts (enumerated server-side) for
    the download list. Any failure renders its OWN sentence — never a blank panel.
    ``log_window_url`` is the base URL the follow / page-back requests append ``?offset=`` /
    ``?behind=`` to; ``log_which`` selects the Events file on that shared route.
    """
    node_name = readmodels.text(attr(attr(server, "node", None), "name", None))
    events = readmodels.text(which) == dcs_log.EVENTS_WHICH
    path = dcs_log.events_log_path(server) if events else dcs_log.dcs_log_path(server)
    directory = dcs_log.dcs_log_dir(server)
    patterns = dcs_log.EVENTS_ARTIFACT_PATTERNS if events else dcs_log.DCS_ARTIFACT_PATTERNS
    chosen = dashboard_page.log_level(request)
    if events:
        # THE EVENTS TAB HAS NO FILTER: every entry is DEBUG, so the tab offers no
        # level links and keeps everything. The shared vocabulary is untouched — the Log tab still
        # offers it, and ``log_level`` is empty here so the follower sends no ``?level=``.
        allowed = dcs_log.LEVEL_FILTERS["all"]
        levels: list[dict] = []
    else:
        allowed = dcs_log.LEVEL_FILTERS[chosen]
        levels = [{"key": key, "label": label,
                   "href": f"{server_url(server_name, tab=LOG_TAB)}&level={key}",
                   "active": key == chosen}
                  for key, label in dcs_log.LEVEL_CHOICES]
    base = {
        "log_window_url": log_window_path(server_name),
        "log_follow_seconds": dcs_log.FOLLOW_SECONDS,
        "log_path": path,
        "log_node": node_name,
        "log_which": dcs_log.EVENTS_WHICH if events else "",
        "log_level": "" if events else chosen,
        "log_levels": levels,
        "log_download_base": log_download_path(server_name),
        "log_lines": (), "log_offset": 0, "log_before": 0, "log_size": 0, "log_identity": "",
        "log_at_start": False, "log_artifacts": (), "log_artifacts_note": "",
    }
    node = _reachable_log_node(request, server)
    # The tab's INITIAL note is the SAME sentence class the window route serves; it is rendered for
    # the request's language HERE too, so the first paint and every follow agree on the language.
    environment = i18n.environment_for(request)
    if node is None:
        return base | {"log_available": False,
                       "log_message": _rendered(environment, NODE_OFFLINE_SENTENCE, node=node_name)}
    artifacts, artifact = await log_artifacts(node, directory, node_name, patterns)
    note = _rendered(environment, artifact["msgid"], **artifact["params"]) if artifact else ""
    base = base | {"log_artifacts": artifacts, "log_artifacts_note": note}
    try:
        state = await _collect_back(node, path, node_name, behind=dcs_log.BEHIND_END,
                                    allowed=allowed, want=dcs_log.TAIL_LINES)
    except _LogUnavailable as ex:
        return base | {"log_available": False,
                       "log_message": _rendered(environment, ex.msgid, **ex.params)}
    message = "" if state["lines"] else _rendered(environment, _empty_message(allowed))
    return base | {"log_available": True, "log_message": message,
                   "log_lines": state["lines"], "log_offset": state["offset"],
                   "log_before": state["before"], "log_size": state["size"],
                   "log_identity": state["identity"], "log_at_start": state["at_start"]}


# ---------------------------------------------------------------------------------- the Chat tab
# The server's in-game chat: the mission plugin's listener records every line into a bounded
# in-memory ring (``plugins.mission.chatlog``) and the console reads it back through the
# ``chat_history`` action. The tab shows the ring's tail, filtered server-side by sender and text,
# and follows it on an event stream while the tab is open. Nothing is written to disk.

#: the "N of M lines" sentence a filtered view states. TRANSLATABLE; rendered by the route.
CHAT_COUNT_LABEL = i18n._("{shown} of {total} lines")

#: the composer's own note, under the field: which colour is which audience.
CHAT_NOTE_SENTENCE = i18n._("Coloured by who can read it: everyone, Red only, Blue only — players "
                            "can only type to everyone, so your side lines are whispers.")

#: the sentence a STOPPED (or otherwise not-running) server's card carries in place of the composer.
CHAT_OFF_SENTENCE = i18n._("The server is not running — there is nobody to send to. Start it from "
                           "the Overview tab.")


def chat_stream_path(server_name: str) -> str:
    """The URL of *server_name*'s chat stream, the name as ONE percent-encoded segment."""
    return mount.url(f"/api/server/{quote(readmodels.text(server_name), safe='')}/chat/stream")


def _chat_pairs(records) -> list[tuple[dict, chat_tail.ChatLine]]:
    """The records a template can show, each paired with its record so ``seq`` stays readable."""
    pairs = []
    for record in records:
        if not isinstance(record, dict):
            continue
        line = chat_tail.from_record(record)
        if line is not None:
            pairs.append((record, line))
    return pairs


def _chat_view(records, *, who: str, q: str, after: int = 0) -> dict:
    """The kept lines, the ``N of M`` counts and the lines newer than *after*.

    ``kept`` is every record the filters keep in the whole ring (the count the tab states);
    ``fresh`` is the subset newer than *after* (what a follower appends).
    """
    pairs = _chat_pairs(records)
    kept = [(record, line) for record, line in pairs if chat_tail.matches(line, who, q)]
    fresh = [line for record, line in kept if int(record.get("seq") or 0) > after]
    return {"kept": [line for _, line in kept], "fresh": fresh, "total": len(pairs),
            "shown": len(kept)}


async def _chat_records(request: Request, server_name: str, *, after: int = 0):
    """The ring's records for *server_name*, plus its newest ``seq`` — or a typed refusal."""
    ctx = actions_page.context_for(request)
    result = await read_action(CHAT_READ_ACTION, ctx, server_name=server_name, after=after)
    if not getattr(result, "success", False):
        return None, 0, readmodels.text(getattr(result, "message", ""))
    data = getattr(result, "data", None) or {}
    records = [record for record in (data.get("lines") or []) if isinstance(record, dict)]
    return records, int(data.get("last_seq") or 0), ""


def _chat_lines_html(environment, records) -> str:
    """The lines rendered by the SAME partial the page includes."""
    return environment.get_template("_chat_lines.html").render(lines=records)


def _chat_count(environment, shown: int, total: int, *, filtered: bool) -> str:
    """The ``N of M lines`` sentence, or empty when no filter is in force."""
    return _rendered(environment, CHAT_COUNT_LABEL, shown=shown, total=total) if filtered else ""


def _chat_frame(environment, view: dict, *, last_seq: int, filtered: bool,
                reset: bool = False) -> str:
    """One SSE frame: the new lines as markup, the cursor and the counts."""
    payload = {"lines": _chat_lines_html(environment, view["fresh"]), "last_seq": last_seq,
               "shown": view["shown"], "total": view["total"], "filtered": filtered,
               "count_label": _chat_count(environment, view["shown"], view["total"],
                                          filtered=filtered),
               "message": "" if view["fresh"] else (
                   _rendered(environment, chat_tail.NO_MATCH_SENTENCE) if filtered else "")}
    if reset:
        payload["reset"] = True
    return f"event: chat\nid: {last_seq}\ndata: {json.dumps(payload)}\n\n"


async def _chat_tab_context(request: Request, server, server_name: str, who: str, q: str) -> dict:
    """The Chat tab's initial render: the ring's tail, filtered, plus the composer."""
    # THE COMPOSER'S TARGET is the RESOLVED server's canonical name — the value its form posts as
    # ``server`` and the one the confirm token is minted for, so the action's own check of that pair
    # (``consume_confirm_token(request, path, name)``) cannot be handed two spellings of one target.
    target = readmodels.text(attr(server, "name", None)) or server_name
    environment = i18n.environment_for(request)
    status = actions_page.state_of(attr(server, "status", None))
    filtered = bool(chat_tail.normalise_filter(who) or chat_tail.normalise_filter(q))
    base = {
        "chat_stream_url": chat_stream_path(server_name),
        "chat_after": 0,
        "chat_who": who,
        "chat_q": q,
        "chat_filtered": filtered,
        "chat_lines": (),
        "chat_available": False,
        "chat_message": "",
        "chat_shown": 0,
        "chat_total": 0,
        "chat_count": "",
        "chat_note_sentence": CHAT_NOTE_SENTENCE,
        "chat_tab_url": server_url(server_name),
        "chat_tab_key": CHAT_TAB,
        "chat_server": target,
        "chat_server_field": actions_page.SERVER_CONFIG_FIELD,
        "chat_action_path": mount.url(actions_page.SERVER_CHAT_PATH),
        "chat_mode": "chat",
        "chat_field": "message",
        "chat_coalition_field": "coalition",
        "chat_audiences": actions_page.SERVER_MESSAGE_AUDIENCE,
        "chat_message_max": actions_page.MESSAGE_FIELD_MAX,
        "chat_confirm_field": actions_page.CONFIRM_FIELD,
        "chat_confirm_token": actions_page.mint_confirm_token(
            request, actions_page.SERVER_CHAT_PATH, target),
        "chat_csrf_field": session.CSRF_FIELD,
        "chat_csrf_token": session.get_csrf_token(request),
        "chat_can_send": status in ("RUNNING", "PAUSED"),
        "chat_off_sentence": CHAT_OFF_SENTENCE,
    }
    records, last_seq, message = await _chat_records(request, server_name)
    if records is None:
        return base | {"chat_message": message}
    view = _chat_view(records, who=who, q=q)
    shown = view["kept"][-chat_tail.TAIL_LINES:]
    sentence = "" if shown else _rendered(
        environment, chat_tail.NO_MATCH_SENTENCE if filtered else chat_tail.MISSING_SENTENCE)
    return base | {"chat_available": True, "chat_message": sentence, "chat_lines": shown,
                   "chat_after": last_seq, "chat_shown": view["shown"], "chat_total": view["total"],
                   "chat_count": _chat_count(environment, view["shown"], view["total"],
                                             filtered=filtered)}


async def chat_event_stream(request: Request, server_name: str, *, after: int, who: str, q: str):
    """The SSE generator of one connection: the ring's new lines while the tab is open.

    The WHOLE ring is read each tick (bounded, in-process, no IO) so the ``N of M`` count stays
    honest; only the lines newer than the cursor are sent. A ``seq`` that went BACKWARDS means the
    process restarted and the ring is empty — the frame then carries ``reset`` and the whole tail,
    so the browser never splices two histories.
    """
    environment = i18n.environment_for(request)
    config = live_page.dashboard_config(request.app)
    registry = live_page.get_registry(request.app, config)
    acquired = registry.try_acquire() if config.enabled else False
    filtered = bool(chat_tail.normalise_filter(who) or chat_tail.normalise_filter(q))
    cursor = max(0, int(after or 0))
    try:
        records, last_seq, _ = await _chat_records(request, server_name)
        if records is None:
            yield _chat_frame(environment, {"fresh": [], "shown": 0, "total": 0},
                              last_seq=0, filtered=filtered)
            return
        reset = cursor > last_seq
        if reset:
            cursor = 0
        view = _chat_view(records, who=who, q=q, after=cursor)
        yield _chat_frame(environment, view, last_seq=last_seq, filtered=filtered, reset=reset)
        cursor = last_seq
        if not config.enabled or not acquired:
            # over the cap (or live updates are off): the client got its snapshot, and the stream
            # closes cleanly rather than queueing for a slot it will never be given
            return
        last_beat = time.monotonic()
        while True:
            await asyncio.sleep(config.refresh_seconds)
            now = time.monotonic()
            if now - last_beat >= config.heartbeat_seconds:
                yield ": keepalive\n\n"
                last_beat = now
            records, last_seq, _ = await _chat_records(request, server_name)
            if records is None:
                continue
            reset = cursor > last_seq
            if reset:
                cursor = 0
            view = _chat_view(records, who=who, q=q, after=cursor)
            if not view["fresh"] and not reset:
                continue
            yield _chat_frame(environment, view, last_seq=last_seq, filtered=filtered, reset=reset)
            cursor = last_seq
    finally:
        if acquired:
            registry.release()


def add_chat_stream_route(router: APIRouter) -> APIRouter:
    """The Chat tab's live route: ``GET /api/server/{name}/chat/stream``."""
    @router.get(CHAT_STREAM_PATH, name="server-chat-stream", response_class=StreamingResponse)
    async def chat_stream(request: Request, name: str, after: str = "0", who: str = "",
                          q: str = "") -> Response:
        # BOTH gates run before the generator exists: the tab's plugin gate and the server's own
        # scope, resolved through the scoped source the page rendered from — so a name the caller
        # cannot see cannot be streamed, and the refusal is the console's 403/404 rather than a
        # stream that dies on its first frame.
        if not action_available(CHAT_READ_ACTION):
            raise chat_request_refused()
        dashboard_page.scoped_server(request, name)
        # THE BROWSER'S OWN RESUME POINT wins over the URL: an EventSource reconnects with the
        # ``Last-Event-ID`` header set to the last frame's id, which is exactly the cursor.
        held = readmodels.text(request.headers.get("last-event-id"))
        cursor = _byte(held if held else after)
        if cursor is None:
            cursor = 0
        return StreamingResponse(chat_event_stream(request, name, after=cursor, who=who, q=q),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    return router


def _log_refuse(status_code: int, sentence: str) -> PlainTextResponse:
    """The honest refusal a log download answers with: ONE sentence in plain text, never an empty file.

    A ``PlainTextResponse`` and NOT an ``HTTPException`` (whose rendered page would talk about
    AUTHORIZATION, false for a log that is simply not there): a download has no page to render its
    failure into, so the sentence IS the answer.
    """
    log.info("Log download answered %d: %s", status_code, sentence)
    return PlainTextResponse(sentence + "\n", status_code=status_code)


def add_log_download_route(router: APIRouter) -> APIRouter:
    """Add THE log-download route (``GET``) — one artifact's own READ control on the Log / Events tab.

    A GET and only a GET: nothing changes, so there is no CSRF dependency. The gate is the cluster log
    panel's own ``logs.view`` (declared for :data:`LOG_DOWNLOAD_PATH`), so the route is exactly as
    reachable as the tab.

    THE PATH NEVER COMES FROM THE REQUEST. The caller names an artifact by the IDENTITY the tab's own
    listing produced (its file NAME); the route RE-ENUMERATES the server's log directory on the node
    and matches that name against the FRESH listing — the full path it then reads is the enumeration's
    own, never a join of request data onto a directory. A crafted id that names nothing in the fresh
    listing is refused, so it can never resolve to a path outside the log directory. The set enumerated
    is the DCS artifacts, PLUS the Events pair only while the debug plugin is active — so ``events.log``
    is served only when it may be, and the Events tab's downloads stay limited to its two files.

    THE FAILURES ARE EACH THEIR OWN SENTENCE, never a zero-byte download: no artifact stated, a node
    the cluster cannot reach, no such file (the listing does not carry it), a node that cannot read it,
    a node that does not answer, a node that answers a failure code, and a log above
    :data:`LOG_DOWNLOAD_MAX_BYTES` — the size, the limit AND the path on the server, so it can be
    fetched from the host. The size is checked BEFORE the bytes are read, so an oversized log is never
    moved through the database.
    """
    @router.get(LOG_DOWNLOAD_PATH, name="server-log-download")
    async def server_log_download(request: Request, name: str, artifact: str = "",
                                  which: str = "") -> Response:
        requested = readmodels.text(name)
        wanted = readmodels.text(artifact)
        if not wanted:
            # A server whose OWN name ends in ``/log/download`` shares this shape; with no artifact
            # stated this path may BE that server's page — render it rather than a 400 nobody meant.
            colliding = f"{requested}/log/download"
            if dashboard_page.server_named(request, colliding) is not None:
                return await _render_server_detail(request, colliding)
            return _log_refuse(400, "An artifact id is required to download a log file.")
        server = dashboard_page.scoped_server(request, name)
        node_name = readmodels.text(attr(attr(server, "node", None), "name", None))
        events = readmodels.text(which) == dcs_log.EVENTS_WHICH
        node = _reachable_log_node(request, server)
        if events and not debug_plugin_active(node if node is not None else attr(server, "node", None)):
            return _log_refuse(403, EVENTS_REFUSED_SENTENCE)
        if node is None:
            return _log_refuse(404, _node_offline_sentence(node_name))
        directory = dcs_log.dcs_log_dir(server)
        # THE EVENTS TAB'S DOWNLOADS ARE ITS TWO FILES: ``which=events`` enumerates
        # ONLY the events pair, so a crafted id for another log is simply not in the listing. The log
        # tab enumerates only the DCS set.
        patterns = (list(dcs_log.EVENTS_ARTIFACT_PATTERNS) if events
                    else list(dcs_log.DCS_ARTIFACT_PATTERNS))
        try:
            entries = await node.list_files(directory, pattern=patterns)
        except FileNotFoundError:
            return _log_refuse(404, f"No log directory on node '{node_name}' yet "
                                    f"(looked for '{directory}').")
        except PermissionError:
            return _log_refuse(403, f"Node '{node_name}' cannot list this server's log directory "
                                    f"(permission denied).")
        except (TimeoutError, asyncio.TimeoutError):
            return _log_refuse(504, f"Node '{node_name}' did not answer in time, so the log files "
                                    f"were not listed.")
        except Exception as ex:  # noqa: BLE001 - every transport failure is an honest sentence
            log.warning("Log download: node '%s' raised %s listing", node_name, type(ex).__name__,
                        exc_info=True)
            return _log_refuse(502, f"Node '{node_name}' could not list the log files "
                                    f"({type(ex).__name__}).")
        chosen = None
        for path, size, mtime in entries:
            if dcs_log.artifact_id(path) == wanted:
                chosen = (path, int(size))
                break
        if chosen is None:
            return _log_refuse(404, f"No log file named '{wanted}' is in this server's log "
                                    f"directory on node '{node_name}'.")
        path, size = chosen
        if size > LOG_DOWNLOAD_MAX_BYTES:
            return _log_refuse(413, f"'{wanted}' is {size} bytes, above the "
                                    f"{LOG_DOWNLOAD_MAX_BYTES}-byte limit this console hands over in "
                                    f"one download. Fetch it from the host: {path}")
        try:
            data = await node.read_file(path)
        except FileNotFoundError:
            return _log_refuse(404, f"'{wanted}' was gone before it could be read (looked for "
                                    f"'{path}').")
        except PermissionError:
            return _log_refuse(403, f"Node '{node_name}' could not read '{wanted}' "
                                    f"(permission denied).")
        except (TimeoutError, asyncio.TimeoutError):
            return _log_refuse(504, f"Node '{node_name}' did not answer in time, so '{wanted}' was "
                                    f"not read.")
        except Exception as ex:  # noqa: BLE001 - every transport failure is an honest sentence
            log.warning("Log download: node '%s' raised %s reading '%s'", node_name,
                        type(ex).__name__, path, exc_info=True)
            return _log_refuse(502, f"Node '{node_name}' could not hand over '{wanted}' "
                                    f"({type(ex).__name__}).")
        if not isinstance(data, (bytes, bytearray)):
            # ``read_file`` is ``bytes | int`` and an ``int`` is a FAILURE CODE, never content.
            return _log_refuse(502, f"Node '{node_name}' answered with a failure code instead of "
                                    f"'{wanted}'.")
        payload = bytes(data)
        if len(payload) > LOG_DOWNLOAD_MAX_BYTES:
            return _log_refuse(413, f"'{wanted}' is {len(payload)} bytes, above the "
                                    f"{LOG_DOWNLOAD_MAX_BYTES}-byte limit this console hands over in "
                                    f"one download. Fetch it from the host: {path}")
        return Response(content=payload, media_type=dcs_log.artifact_media_type(wanted),
                        headers={"Content-Disposition":
                                 f'attachment; filename="{_safe_filename(wanted)}"'})

    return router


def add_server_status_route(router: APIRouter) -> APIRouter:
    """Add THE status route (``GET``) — the server page's own status poll.

    A GET answering JSON with the CURRENT status as the markup the page itself renders (the partial
    ``_server_status.html``): the dot and the word, from the SAME read model the initial render used
    (``readmodels.servers.server_view``). The gate is the server page's own capability
    (``servers.view``, declared for :data:`SERVER_STATUS_PATH`) applied through the SCOPED name
    resolution, so this poll is exactly as reachable as the page it refreshes — a caller who may not
    open the page cannot poll its status either.

    A SERVER WHOSE NAME ITSELF ENDS IN ``/status`` cannot be swallowed by this route: its own page URL
    carries the SAME shape as a status URL for a shorter server, so the LONGER name
    (``<name>/status``) is checked first through the SAME scoped lookup — when that names a server the
    caller can see, ITS PAGE is rendered, and the status route must never make a server's page
    unreachable. The failure shapes are the page's own: an unknown name is the console's 404, and an
    out-of-scope one the console's 403 (both from ``scoped_server``).
    """
    @router.get(SERVER_STATUS_PATH, name="server-status")
    async def server_status(request: Request, name: str) -> Response:
        requested = readmodels.text(name)
        colliding = f"{requested}/status"
        if dashboard_page.server_named(request, colliding) is not None:
            return await _render_server_detail(request, colliding)
        server = dashboard_page.scoped_server(request, requested)
        view = server_view(server)
        html = i18n.render_fragment(request, "_server_status.html", status=view.status)
        # no-store: a polled status must always be the CURRENT one, never a cached mark. ``word`` is
        # the RAW status: the page's script compares it with the one it was rendered for and reloads
        # when they differ, because a state change invalidates every OTHER fact on the tab too (the
        # mission block, the weather, the seats, the extensions) — an operator who starts a server
        # otherwise sits on a page that still says "not running".
        return JSONResponse({"status": html, "word": view.status.word},
                            headers={"Cache-Control": "no-store"})

    return router


def add_scheduler_hints_route(router: APIRouter) -> APIRouter:
    """Add THE Scheduler review panel's completion-hints route (``GET``).

    A READ of the scheduler plugin's own schema, declared on the server page's capability set with
    ``scheduler.view`` (:data:`SCHEDULER_HINTS_PATH`) — the panel that fetches it is drawn for the same
    audience. The scope and the section ride in the query, exactly as they do on the check URL.
    """
    @router.get(SCHEDULER_HINTS_PATH, name="scheduler-hints")
    async def scheduler_config_hints(request: Request) -> Response:
        return scheduler_hints(request)

    return router


# --------------------------------------------------------------------------- the Overview tab's data
# The card's facts that are NOT a read of the process: the server's extension render, the live fog
# reading behind its visibility and the scheduler's per-server plan. Each is an RPC or a plugin
# lookup, so each lives HERE (the log tab's own rule: a read model must not await) and each degrades
# to \"nothing to show\" — a card that cannot be filled is left out, never rendered empty.


def preset_image_path(server_name: str) -> str:
    """The URL of *server_name*'s preset thumbnail — the name as ONE percent-encoded segment.

    Built from the SERVER name only. The picture's own name is never part of the URL: it comes from
    that server's reported weather and is resolved by the route, so nothing a link carries can name a
    file.
    """
    return mount.url(f"/fleet/{quote(readmodels.text(server_name), safe='')}/weather/preset.png")


def _preset_image_refuse(status_code: int, sentence: str) -> PlainTextResponse:
    """The honest refusal an image request answers with: ONE sentence in plain text, never bytes.

    The console's download-refusal shape (``_refuse`` / ``_log_refuse``): a picture has no page to
    render its failure into, so the sentence IS the answer, and it stays English for the same reason
    — these are the same class of body, and the card's own enhancement hides the ``<img>`` when the
    request fails, so a missing picture draws nothing at all.
    """
    log.info("Preset image answered %d: %s", status_code, sentence)
    return PlainTextResponse(sentence + "\n", status_code=status_code)


def add_preset_image_route(router: APIRouter) -> APIRouter:
    """Add THE preset-thumbnail route (``GET``) — the cloud preset's mission-editor picture.

    A READ: it changes nothing, so it is a GET, and it declares the server page's own capability
    (``servers.view``) resolved through the SCOPED server lookup, so a caller who may not open the
    page cannot read its server's picture either. The URL names the SERVER and nothing else.

    Every failure is its own plain sentence — never a zero-byte 200 that renders as a broken
    thumbnail: the node is offline or unknown (404), the reported name is unusable (400), the picture
    is not there (404), the node cannot read it (403) or raises (502), it does not answer in time
    (504), and one above the cap is refused with its size and the path to fetch it from (413).
    """
    @router.get(PRESET_IMAGE_PATH, name="server-preset-image")
    async def preset_image(request: Request, name: str) -> Response:
        server = dashboard_page.scoped_server(request, name)
        node = _reachable_log_node(request, server)
        node_name = readmodels.text(attr(node, "name", None)) or readmodels.text(
            attr(attr(server, "node", None), "name", None))
        if node is None:
            return _preset_image_refuse(404, _node_offline_sentence(node_name))
        view = server_view(server)
        thumbnail = view.weather.thumbnail if view.weather else ""
        path = preset_image_file(node, thumbnail)
        if path is None:
            return _preset_image_refuse(
                400, f"Server '{name}' reported no usable cloud-preset picture"
                     + (f" (thumbnailName '{thumbnail}')." if thumbnail else "."))
        try:
            data = await node.read_file(path)
        except FileNotFoundError:
            return _preset_image_refuse(404, f"'{thumbnail}' is not in this server's DCS installation "
                                            f"(looked for '{path}').")
        except PermissionError:
            return _preset_image_refuse(403, f"Node '{node_name}' cannot read '{path}' "
                                            f"(permission denied).")
        except (TimeoutError, asyncio.TimeoutError):
            return _preset_image_refuse(504, f"Node '{node_name}' did not answer in time, so the "
                                            f"picture was not read.")
        except Exception as ex:  # noqa: BLE001 - every transport failure is an honest sentence
            log.warning("Preset image: node '%s' raised %s reading '%s'", node_name,
                        type(ex).__name__, path, exc_info=True)
            return _preset_image_refuse(502, f"Node '{node_name}' could not hand over '{thumbnail}' "
                                            f"({type(ex).__name__}).")
        if not isinstance(data, (bytes, bytearray)):
            # ``read_file`` is ``bytes | int`` and an ``int`` is a FAILURE CODE, never content.
            return _preset_image_refuse(502, f"Node '{node_name}' answered with a failure code "
                                            f"instead of '{thumbnail}'.")
        payload = bytes(data)
        if len(payload) > PRESET_IMAGE_MAX_BYTES:
            return _preset_image_refuse(413, f"'{thumbnail}' is {len(payload)} bytes, above the "
                                            f"{PRESET_IMAGE_MAX_BYTES}-byte limit this console hands "
                                            f"over as a thumbnail. Fetch it from the host: {path}")
        return Response(content=payload, media_type=PRESET_IMAGE_MEDIA_TYPE,
                        headers={"Cache-Control": "private, max-age=300"})

    return router


#: the sentence for a node the cluster cannot reach on the mission-weather read — the same answer for
#: offline and unknown. Worded for a MISSION: the log route's own offline sentence names the log, which
#: is not what this read was asked for. A plain sentence, like the node-read routes' other failures.
MISSION_WEATHER_NODE_OFFLINE = ("Node '{node}' is offline or unknown, so its mission's weather cannot "
                                "be read from this console.")


def mission_weather_path(server_name: str) -> str:
    """The URL of *server_name*'s mission-weather read — the name as ONE percent-encoded segment."""
    return mount.url(f"/fleet/{quote(readmodels.text(server_name), safe='')}/weather/mission.json")


def _weather_refuse(status_code: int, sentence: str) -> PlainTextResponse:
    """The honest refusal the mission-weather read answers with: ONE sentence in plain text.

    The console's node-read shape (``_preset_image_refuse`` / ``_log_refuse``): a JSON read that
    cannot answer carries the console's own sentence, never a document of zeros or defaults.
    """
    log.info("Mission weather answered %d: %s", status_code, sentence)
    return PlainTextResponse(sentence + "\n", status_code=status_code)


def _weather_original(value: str) -> bool:
    """The dialog's "apply them to the original mission" box as the read's own flag.

    The launch applies its weather to the ORIGINAL mission file by default (``use_orig`` is on in the
    launch action's own signature), so a request that states nothing reads the original as well. Only
    a stated OFF value reads the file the server is on.
    """
    text = readmodels.text(value).strip().lower()
    return text not in ("0", "false", "no", "off")


def add_mission_weather_route(router: APIRouter) -> APIRouter:
    """Add THE mission-weather read route (``GET``) — the launch dialog's own prefill read.

    A GET and only a GET: nothing changes, so there is no CSRF and no audit entry. The weather is read
    through the ``read_mission_weather`` READ action — the console never opens a mission file, resolves
    a ``.dcssb`` copy or parses a ``.miz`` itself. The MISSION is an index or a logical NAME (a query
    parameter, never a path): the action resolves it against the server's own list, so a request that
    names a PATH is refused.

    ``original`` follows the launch's own "apply them to the original mission" box: on reads the
    ``.orig`` twin the launch bases its rewrite on, off the file the server is on — the same choice
    ``ServerImpl.apply_mission_changes`` makes (``get_orig_file(selected) if use_orig else selected``).

    It answers JSON — the mission's weather as the wizard's own dotted-key values (``values``) plus the
    mission's FILE NAME (``name``) for the dialog's line — and every failure is its own plain sentence
    with its own status, never a document of zeros or defaults.
    """
    @router.get(MISSION_WEATHER_PATH, name="mission-weather")
    async def mission_weather(request: Request, name: str, mission: str = "",
                              original: str = "") -> Response:
        server = dashboard_page.scoped_server(request, name)
        node = _reachable_log_node(request, server)
        node_name = readmodels.text(attr(node, "name", None)) or readmodels.text(
            attr(attr(server, "node", None), "name", None))
        if node is None:
            return _weather_refuse(404, MISSION_WEATHER_NODE_OFFLINE.format(node=node_name))
        result = await actions_page.read_mission_weather(request, readmodels.text(name),
                                                         readmodels.text(mission),
                                                         original=_weather_original(original))
        if result is None:  # pragma: no cover - the access gate refuses an unresolved identity
            return _weather_refuse(403, "Not authorized.")
        if not bool(getattr(result, "success", False)):
            message = (readmodels.text(getattr(result, "message", ""))
                       or "The mission's weather could not be read.")
            status = int(getattr(result, "status", 0) or 0) or 502
            return _weather_refuse(status, message)
        # THE DOTTED-KEY VALUES come from the tree's OWN reader — the wizard's ``preset_values`` — so a
        # second reader can never drift from what the wizard's steps draw.
        values = presets_page.preset_values("", getattr(result, "document", None) or {}, {})
        # …stated in the unit the dialog's own boxes hold: the read fills CONTROLS, not the file.
        values = presets_page.display_values(
            values, feet=weather_fields.uses_feet(i18n.resolve_language(request)))
        return JSONResponse({"values": values,
                             "name": readmodels.text(getattr(result, "mission_name", ""))},
                            headers={"Cache-Control": "no-store"})

    return router


@cache_with_expiration(expiration=EXTENSIONS_SECONDS)
async def _extension_views(server) -> tuple[ExtensionView, ...]:
    """The extensions *server* reports, or ``()`` — ONE node RPC, cached, never awaited twice.

    The embed renders extensions only for a RUNNING or PAUSED server (the caller applies that gate: a
    stopped server has no extension host to ask), and this read is cached because it is a node RPC
    rather than a process read. It answers ``()`` on ANY failure — a node that does not answer within
    :data:`EXTENSIONS_TIMEOUT_SECONDS`, an installation whose extensions cannot render, a server
    double with no such method — because a card that cannot be filled is left out, and a page render
    must not wait a minute on a slow node for a decorative list. The timed-out request keeps running,
    so the node's own cache is still filled for the next render.
    """
    try:
        extensions = await asyncio.wait_for(server.render_extensions(), EXTENSIONS_TIMEOUT_SECONDS)
    except Exception as ex:  # noqa: BLE001 - no extensions is a state, not an error
        log.debug("Overview: no extensions for '%s' (%s): %s",
                  readmodels.text(attr(server, "name", None)), type(ex).__name__, ex)
        return ()
    out: list[ExtensionView] = []
    for extension in extensions or ():
        if not isinstance(extension, dict):
            continue
        ext_name = readmodels.text(extension.get("name"))
        if not ext_name:
            continue
        version = readmodels.text(extension.get("version"))
        value = readmodels.text(extension.get("value"))
        #: an extension that reports NO version fills the field with a placeholder of its own
        #: ("n/a"), and printing "vn/a" is worse than printing nothing: these are the spellings that
        #: mean "there is no version", not a version.
        out.append(ExtensionView(name=ext_name,
                                 value=value,
                                 parts=value_parts(value),
                                 version="" if version.lower() in ("n/a", "n.a.", "na", "-", "none")
                                 else version))
    return tuple(out)


@cache_with_expiration(expiration=LIVE_VISIBILITY_SECONDS)
async def _live_visibility(server) -> int:
    """The LIVE visibility DCS reports, in metres, or ``0`` when it cannot be read.

    The bot's own status embed asks the mission for ``getFog`` when a server is running, because
    DYNAMIC weather moves the visibility after the mission starts — the mission file's own figure is
    then stale. The same read, the same RPC and the same cache window (the embed caches it for 300 s);
    ``0`` means \"nothing to add\", so the caller keeps the mission's own figure rather than printing
    a zero.
    """
    try:
        result = await server.send_to_dcs_sync({"command": "getFog"})
        visibility = result.get("visibility") if isinstance(result, dict) else None
        if visibility is not None:
            return int(visibility)
    except (TimeoutError, asyncio.TimeoutError):
        pass
    except Exception as ex:  # noqa: BLE001 - an unreadable fog value is a state, not an error
        log.debug("Overview: no live visibility for '%s' (%s): %s",
                  readmodels.text(attr(server, "name", None)), type(ex).__name__, ex)
    return 0


async def launched_preset_record(server) -> tuple[str, bool]:
    """The launch record for *server*, read from the ``servers`` row the NODE wrote.

    THE ONE READ OF THE RECORD. The row is written by the node that rewrites the mission, so the fact
    is NOT on the live server object the console holds — for a remote node's server that object
    carries nothing about it. The database is the ONE home, so this is a query, never a read off
    ``server``. The fact is keyed by the NAMED server (``servers.server_name``), never by the instance
    slot, so a slot rebound to another server cannot hand this one the previous server's record. The
    pool is the in-process service bus's own (the console runs inside the bot), so no second connection
    is opened. Any failure — no bus yet, an early boot, an unreachable database, no row for this
    server — yields ``("", False)``: the page renders NO label rather than a guess, the same outcome as
    a load that applied no preset.
    """
    try:
        from core import ServiceRegistry
        from services.servicebus import ServiceBus
        bus = ServiceRegistry.get(ServiceBus)
        pool = getattr(bus, "apool", None)
        server_name = readmodels.text(attr(server, "name", None))
        if pool is None or not server_name:
            return "", False
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT launched_preset, launched_preset_temporary FROM servers "
                "WHERE server_name = %s", (server_name,))
            row = await cursor.fetchone()
        if not row:
            return "", False
        return readmodels.text(row[0]), bool(row[1])
    except Exception as ex:  # noqa: BLE001 - an unreadable record renders no label, never an error
        log.debug("Overview: no launched preset for '%s' (%s): %s",
                  readmodels.text(attr(server, "name", None)), type(ex).__name__, ex)
        return "", False


def _scheduler():
    """The Scheduler plugin, or ``None`` — a RUNTIME object, resolved per render.

    ``BotService.bot`` is ``None`` early in a boot and after a takeover (the same rule the auth layer
    follows), and the cog is absent on an installation without the plugin, so both are tolerated: no
    scheduler means no schedule card.
    """
    try:
        from core import ServiceRegistry
        from services.bot import BotService
        bot = getattr(ServiceRegistry.get(BotService), "bot", None)
        cogs = getattr(bot, "cogs", None)
        return cogs.get("Scheduler") if cogs else None
    except Exception as ex:  # noqa: BLE001 - an installation without a scheduler has no plan to show
        log.debug("Overview: the scheduler plugin is not reachable (%s): %s", type(ex).__name__, ex)
        return None


def _schedule_offset(config: dict) -> str:
    """The plan's UTC offset as ``+02:00``, or ``''`` for UTC itself — the embed's own label."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        tz = ZoneInfo(config["timezone"]) if "timezone" in config else None
    except Exception:  # noqa: BLE001 - an unknown zone name falls back to this host's own offset
        tz = None
    now = datetime.now().astimezone()
    if tz is not None:
        now = now.astimezone(tz)
    offset = now.utcoffset()
    hours, remainder = divmod(int(offset.total_seconds()) if offset is not None else 0, 3600)
    minutes = abs(int(remainder)) // 60
    if hours == 0 and minutes == 0:
        return ""
    sign = "+" if hours >= 0 else "-"
    return f"{sign}{abs(hours):02d}:{minutes:02d}"


def schedule_view(server) -> dict | None:
    """The server's own scheduler plan for the card, or ``None`` when there is none to show.

    Read through the PLUGIN's own ``get_config`` so the DEFAULT/instance merge, the timezone and the
    day strings are the scheduler's answer — never a second parse of ``plugins/scheduler.yaml`` here.
    The default plan (``00-24`` = ``YYYYYYY``, i.e. always on) yields ``None``: the embed omits the
    field in that case, and a card saying \"always on\" on every server is noise, not information.
    """
    scheduler = _scheduler()
    if scheduler is None:
        return None
    try:
        config = scheduler.get_config(server)
    except Exception as ex:  # noqa: BLE001 - a plugin that cannot answer the card's question
        log.debug("Overview: no schedule for '%s' (%s): %s",
                  readmodels.text(attr(server, "name", None)), type(ex).__name__, ex)
        return None
    if not isinstance(config, dict):
        return None
    schedule = config.get("schedule")
    if not isinstance(schedule, dict) or not schedule or schedule == {"00-24": "YYYYYYY"}:
        return None
    rows = [{"period": readmodels.text(period),
             "glyphs": [SCHEDULE_GLYPHS.get(letter, "") for letter in str(days)]}
            for period, days in schedule.items() if str(period) != "timezone"]
    if not rows:
        return None
    return {"offset": _schedule_offset(config), "rows": rows}


def scheduler_file(request: Request):
    """The scheduler's global config entry, or ``None`` when this installation has no such file.

    Resolved through the Settings area's OWN discovery (``resolve_file``), so the tab and the
    Settings page can never disagree about which file they mean, and a name that is not an actual
    file is a miss here rather than a 404 raised into the tab.
    """
    try:
        return settings_page.resolve_file(request, SCHEDULER_FILE_KIND, SCHEDULER_FILE_NAME)
    except HTTPException:
        return None


def scheduler_hints_url(server_name: str, *, shared: bool = False) -> str:
    """The review panel's completion-hints URL — the server it edits, and the section it edits.

    The scope rides in the query exactly as it does on the panel's check URL, because the panel posts
    its text and nothing else; ``shared`` is the same carrier the wizard keeps its section in, so the
    hints of the ``DEFAULT`` sheet are the ``DEFAULT`` block's.
    """
    query = {settings_page.SCHEDULER_SCOPE_FIELD: readmodels.text(server_name)}
    if shared:
        query[scheduler_plan.SHARED_FIELD] = "1"
    return mount.url(SCHEDULER_HINTS_PATH) + "?" + urlencode(query)


def scheduler_hints(request: Request) -> JSONResponse:
    """The review panel's completion hints: the schema tree, rooted at the BLOCK being edited.

    The container is read from the same two symbols the save reads — the file's ``DEFAULT`` key while
    the panel edits the shared section, otherwise ``scheduler_block_key(server)``, the path the write
    guard resolves — so the keys offered are the keys that block may carry and never the whole file's.
    A scope naming no server this caller may view answers an empty path map, never a tree rooted
    somewhere else; nothing here reads the scheduler file.
    """
    entry = scheduler_file(request)
    if entry is None:
        raise HTTPException(status_code=404)
    scope = readmodels.text(request.query_params.get(settings_page.SCHEDULER_SCOPE_FIELD)).strip()
    server = dashboard_page.server_named(request, scope) if scope else None
    access = settings_page.scheduler_access(request, server) if server is not None else None
    if access is None or not access.view:
        return JSONResponse({"paths": {}}, headers={"Cache-Control": "no-store"})
    if scheduler_plan.shared_target(request.query_params):
        if not access.shared:
            return JSONResponse({"paths": {}}, headers={"Cache-Control": "no-store"})
        container = scheduler_plan.SHARED_KEY
    else:
        container = settings_page.scheduler_block_key(server)
    return JSONResponse(config_hints.payload(list(entry.schema_files), container=container,
                                            request=request),
                        headers={"Cache-Control": "no-store"})


def _scheduler_document(entry) -> dict:
    """The scheduler file's document with its comments, or ``{}`` when it cannot be read.

    The round-trip reader the writer uses, so the block the tab calls the server's own is the block a
    save would edit. An unreadable or unparsable file yields ``{}``: the plan still renders (the
    plugin's merge is a different read), and the page says its provenance is unknown.
    """
    try:
        from core.utils import configwrite
        document = configwrite.load_config_file(entry.path)
    except Exception as ex:  # noqa: BLE001 - an unreadable file must not blank the whole tab
        log.debug("Scheduler tab: %s could not be read for provenance (%s): %s",
                  entry.path, type(ex).__name__, ex)
        return {}
    return document if isinstance(document, dict) else {}


def _scheduler_step_urls(request: Request, server_name: str) -> list[dict]:
    """The step rail's links: the CURRENT plan stays in the address, only the step changes.

    The review step's form POSTs, so its rail cannot be submit buttons (they would fire the save).
    Links carry the same query string the page was opened with, minus ``tab``/``step``, so following
    one keeps every value the wizard already collected — the same state-in-the-URL rule the GET steps
    follow.
    """
    carried = [(name, value) for name, value in request.query_params.multi_items()
               if name not in ("tab", "step")]
    query = urlencode(carried)
    base = server_url(server_name, tab=SCHEDULER_TAB)
    return [{"value": value, "label": label, "blurb": blurb,
             "url": f"{base}&step={value}" + (f"&{query}" if query else "")}
            for value, label, blurb in SCHEDULER_STEP_LABELS]


async def mission_scan(request: Request, server_name: str):
    """Every mission FILE under *server_name*'s missions directory, through ``list_missions``.

    The action scans the directory recursively and answers the missions-directory-relative ``path``
    of each ``.miz`` / ``.sav`` — including files the DCS mission list does not carry. The caller
    reads it as a ``MissionListResult``; a refusal is ``None`` at the pick, never a 500.
    """
    return await read_action("list_missions", actions_page.context_for(request),
                             server_name=server_name)


def mission_file_rows(result) -> list[dict]:
    """The rows the file pick is built from: each scanned file's relative ``path``."""
    entries = getattr(result, "missions", None)
    if entries is None:
        data = getattr(result, "data", None)
        entries = data.get("missions") if isinstance(data, dict) else None
    rows: list[dict] = []
    for entry in entries or ():
        if not isinstance(entry, dict):
            continue
        path = readmodels.text(entry.get("path"))
        if path:
            rows.append({"path": path})
    return rows


async def _scheduler_pick_reads(request: Request, server, server_name: str):
    """The three reads the closed picks are built from: the DCS mission list, the mission files and
    the node's preset files.

    THREE reads, each independent: the ``get_mission_list`` ACTION (the indexed list the Missions tab
    shows), the ``list_missions`` ACTION (the recursive directory scan, which also finds files the
    DCS list does not carry) and ``pages/presets.node_preset_files``. Steps 2 and 3 draw the SAME
    picks (the ``startup`` block and one entry of the ``action`` list state the same keys), so both
    steps make these reads. Each answer is ``None`` when it could not be made, and that pick then
    draws its text box beside the sentence that says why — one failed read never blanks another.
    """
    missions = None
    try:
        result = await actions_page.mission_list(request, server_name)
    except Exception as ex:  # noqa: BLE001 - a pick without a list is a text box, never a 500
        log.debug("Scheduler step 2: no mission list for '%s' (%s): %s",
                  server_name, type(ex).__name__, ex)
        result = None
    if result is not None and bool(getattr(result, "success", False)):
        data = getattr(result, "data", None)
        rows = mission_rows(data if isinstance(data, dict) else {}, server_name)
        missions = [{"index": row["index"], "name": row["name"], "path": row["path"]}
                    for row in rows if row["index"] is not None]
    mission_files = None
    try:
        scanned = await mission_scan(request, server_name)
    except Exception as ex:  # noqa: BLE001 - the same rule as the mission list
        log.debug("Scheduler step 2: no mission files for '%s' (%s): %s",
                  server_name, type(ex).__name__, ex)
        scanned = None
    if scanned is not None and bool(getattr(scanned, "success", False)):
        mission_files = mission_file_rows(scanned)
    presets: list | None = None
    try:
        records = await presets_page.node_preset_files(attr(server, "node", None))
    except Exception as ex:  # noqa: BLE001 - the same rule as the mission read
        log.debug("Scheduler step 2: no preset files for '%s' (%s): %s",
                  server_name, type(ex).__name__, ex)
        records = ([], False)
    presets = [(label, path, list(names)) for label, path, names in records[0] if names]
    return missions, mission_files, presets or None


async def _scheduler_tab_context(request: Request, server, server_name: str) -> dict:
    """The Scheduler tab's data: the server's plan READ-ONLY, or why it cannot be shown.

    TWO reads, never a third merge. The EFFECTIVE plan comes from the plugin's own ``get_config``
    (``core/plugin.py``), which is the merge the bot applies; the RAW blocks come from the file, and
    exist only to say which keys the server inherits from ``DEFAULT``. Nothing here writes, and the
    tab offers no control that could.

    Four exclusive states, each with its own sentence: ``plan`` (the effective plan), ``empty`` (the
    plugin merged nothing for this server — or could not answer), ``no-plugin`` (the scheduler is not
    in this process) and ``no-file`` (this installation has no scheduler configuration at all). The
    last three link to Settings, because that is where the file is read and written.
    """
    access = settings_page.scheduler_access(request, server)
    # THE ONE-SHOT NOTICE of a write is popped HERE, before anything is computed: a save's outcome
    # decides whether the page renders the file's plan or the plugin's (see below).
    notice = actions_page.pop_notice(request)
    context: dict = {
        "scheduler_state": SCHEDULER_STATE_NO_FILE,
        "scheduler_sentence": SCHEDULER_NO_FILE,
        # WHAT THIS VIEWER MAY DO WITH THIS SERVER'S BLOCK, from the ONE access function: the
        # landing hides the wizard link (and the review step the expert panel) on these two facts.
        "scheduler_can_write": access.write,
        "scheduler_can_expert": access.expert,
        "scheduler_settings_url": settings_page.SETTINGS_PATH,
        "scheduler_settings_link": SCHEDULER_SETTINGS_LINK,
        "scheduler_file_name": "",
        "scheduler_block": "",
        "scheduler": None,
        "scheduler_keys_known": False,
        "scheduler_days": scheduler_plan.WEEKDAYS,
        "scheduler_legend": scheduler_plan.legend(),
        # THE STEP: absent is the landing, an unusable value is the first step — one normalisation,
        # beside the tab's own. Every step is a GET on this same page route.
        "step": scheduler_plan.normalise_step(request.query_params.get("step")),
        "scheduler_form_action": server_url(server_name),
        "scheduler_cancel_url": server_url(server_name, tab=SCHEDULER_TAB),
        "scheduler_wizard_url": (server_url(server_name, tab=SCHEDULER_TAB)
                                 + "&step=" + scheduler_plan.SCHEDULER_STEPS[0]),
        "scheduler_steps": scheduler_plan.SCHEDULER_STEPS,
        "scheduler_step_labels": SCHEDULER_STEP_LABELS,
    }
    entry = scheduler_file(request)
    if entry is None:
        return context
    context["scheduler_settings_url"] = settings_page.file_url(entry)
    context["scheduler_file_name"] = entry.display

    scheduler = _scheduler()
    if scheduler is None:
        return context | {"scheduler_state": SCHEDULER_STATE_NO_PLUGIN,
                          "scheduler_sentence": SCHEDULER_NO_PLUGIN}
    try:
        effective = scheduler.get_config(server)
    except Exception as ex:  # noqa: BLE001 - a plugin that cannot answer is an empty state, not a 500
        log.debug("Scheduler tab: no plan for '%s' (%s): %s",
                  server_name, type(ex).__name__, ex)
        return context | {"scheduler_state": SCHEDULER_STATE_EMPTY,
                          "scheduler_sentence": SCHEDULER_NO_PLAN}
    if not scheduler_plan.has_plan(effective):
        return context | {"scheduler_state": SCHEDULER_STATE_EMPTY,
                          "scheduler_sentence": SCHEDULER_EMPTY}

    node_name = readmodels.text(attr(attr(server, "node", None), "name", None))
    instance_name = readmodels.text(attr(attr(server, "instance", None), "name", None)) or server_name
    document = _scheduler_document(entry)
    path = scheduler_plan.block_path(document, node_name, instance_name)
    raw = scheduler_plan.raw_block(document, node_name, instance_name)
    default = scheduler_plan.default_block(document)
    # THE SHARED SWITCH: an Admin may edit the file's ``DEFAULT`` block instead of this server's —
    # the one place a hoster states a regular nightly restart once for every server. The section
    # being edited moves the whole view with it: the block path, the block the file states, what is
    # inherited (nothing at all sits above ``DEFAULT``) and the plan the steps render. A caller who
    # is not an Admin gets no switch, whatever the query states.
    shared_allowed = settings_page.scheduler_access(request, server).shared
    shared = shared_allowed and scheduler_plan.shared_target(request.query_params)
    if shared:
        path = scheduler_plan.SHARED_KEY
        raw = scheduler_plan.block_at(document, path)
        default = {}
        source = scheduler_plan.file_plan(document, path, {})
    # RIGHT AFTER A SAVE the page renders the plan the FILE states, not the plugin's cached merge.
    # The cache is the merge the plugin made when it loaded, so it still answers with the plan from
    # BEFORE the save: the review step would then compute a block from an out-of-date plan and show
    # a block the file no longer carries — and saving again would write that stale answer over the
    # file. Only a save leaves a notice with an ``applies`` story, which is what tells the two apart.
    if not shared:
        source = effective
        if notice and notice.get("applies") is not None:
            source = scheduler_plan.file_plan(document, path, default) or effective
    view = scheduler_plan.plan_view(source, raw, default)
    # THE PICK READS: steps 2 and 3 draw CLOSED lists (the mission ids, the mission files and the
    # grouped preset picker), so those three reads happen only on those two steps — the landing and
    # the other steps cost no RPC, and a pick with no read behind it renders its text box instead.
    missions = mission_files = presets = None
    if context["step"] in ("2", "3"):
        missions, mission_files, presets = await _scheduler_pick_reads(request, server,
                                                                       server_name)
    # THE WIZARD'S OWN VIEW: the plan the steps render (this step's posted values over the effective
    # plan), what each step carries, and the computed next fires.
    wizard = scheduler_plan.wizard_view(source, request.query_params, raw, default,
                                        step=context["step"], missions=missions,
                                        mission_files=mission_files, presets=presets,
                                        shared_allowed=shared_allowed, shared=shared)
    # THE REVIEW STEP renders the SAME override the save writes (one producer, two readers), and the
    # form below POSTs the plan it was shown — the file's own revision rides along so a page rendered
    # before a change cannot write over it.
    review = None
    block_yaml = ""
    if context["step"] == scheduler_plan.SCHEDULER_REVIEW_STEP:
        review = scheduler_plan.review_view(default, raw, wizard["plan"])
        # THE BLOCK THIS SAVE PRODUCES, at the path the SAVE writes it, as YAML: the override the
        # save applies, read off a copy of the document, so DEFAULT and the other servers are never
        # part of the text — and the Expert Mode text starts as exactly what a plain save writes.
        # THE SHARED SAVE prints the DEFAULT block; a per-server save prints the block at the path
        # that save WRITES, which exists whether or not the file states one today.
        block_yaml = scheduler_plan.block_yaml(
            document,
            path if shared else settings_page.scheduler_block_key(server),
            default, raw, wizard["plan"])
    from core.utils import configwrite

    return context | {
        "scheduler_state": SCHEDULER_STATE_PLAN,
        "scheduler_sentence": "",
        "scheduler": view,
        "scheduler_keys_known": bool(document),
        # the block this server's OWN values live at, as the file spells it — empty when it has none
        "scheduler_block": ".".join(path),
        "wizard": wizard,
        "scheduler_review": review,
        # THE REVIEW STEP'S YAML PANEL: the block the save produces, the two carriers an Expert Mode
        # post rides in, and the panel's validate URL — the wizard's OWN route, with the server in the
        # query because the editor posts the block and the token and nothing else.
        "scheduler_block_yaml": block_yaml,
        "scheduler_block_yaml_field": scheduler_plan.BLOCK_YAML_FIELD,
        "scheduler_expert_field": settings_page.SETTINGS_EXPERT_FIELD,
        "scheduler_validate_url": (settings_page.SCHEDULER_VALIDATE_PATH + "?"
                                   + urlencode({settings_page.SCHEDULER_SCOPE_FIELD: server_name})),
        # THE PANEL'S COMPLETION SOURCE: the scheduler schema, rooted at the block this sheet writes —
        # the server's own block, or ``DEFAULT`` while the shared section is the one being edited.
        "scheduler_hints_url": scheduler_hints_url(server_name, shared=shared),
        "scheduler_save_url": settings_page.SCHEDULER_SAVE_PATH,
        "scheduler_scope_field": settings_page.SCHEDULER_SCOPE_FIELD,
        "scheduler_scope_name": server_name,
        # THE SHARED SAVE: what the page states about the section it is editing, so the header, the
        # review lead and the hidden target carrier all read ONE answer.
        "scheduler_shared": shared,
        "scheduler_shared_allowed": shared_allowed,
        "scheduler_shared_field": scheduler_plan.SHARED_FIELD,
        "scheduler_shared_toggle_field": scheduler_plan.SHARED_TOGGLE_FIELD,
        "scheduler_shared_on": scheduler_plan.SHARED_ON,
        "scheduler_shared_off": scheduler_plan.SHARED_OFF,
        "scheduler_shared_block": ".".join(scheduler_plan.SHARED_KEY),
        # THE WAY BACK from the review step is a LINK, not a button: its form posts to the SAVE
        # route, where a "switch section" press would be read as a save of the section it left.
        "scheduler_shared_back_url": (readmodels.server_url(server_name, tab="scheduler")
                                      + "&step=1"),
        "scheduler_revision_field": settings_page.SETTINGS_REVISION_FIELD,
        "scheduler_revision": configwrite.config_revision(entry.path),
        "scheduler_step_urls": _scheduler_step_urls(request, server_name),
        # the save's outcome (or its refusal) is shown ONCE on the step it returns to
        "notice": notice,
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
    }


def _bot_version() -> str:
    """The console's own DCSServerBot version, or ``''`` — the embed footer's other half.

    The server's DCS build comes from its node (``ServerView.dcs_version``); the bot's own version is
    the one SERVING the page, so it is read from the console's node at render time. Both halves are
    the embed footer's, in its own order.
    """
    try:
        from core import ServiceRegistry
        from services.bot import BotService
        node = getattr(ServiceRegistry.get(BotService), "node", None)
    except Exception:  # noqa: BLE001 - early in a boot there is no service to ask
        return ""
    version = readmodels.text(getattr(node, "bot_version", None))
    sub = getattr(node, "sub_version", None)
    if version and sub is not None:
        return f"{version}.{sub}"
    return version


async def _overview_context(request: Request, server, view) -> dict:
    """The Overview tab's data: the shared ``ServerView`` plus the reads that are not in it.

    The ``ServerView`` is rebuilt only to carry the LIVE visibility (a running server's fog reading
    replaces the mission file's own figure, exactly as the embed prefers it); every other fact still
    comes from the ONE per-server read model the heading renders, so a figure shown twice cannot
    disagree. The extensions and the schedule are separate because neither is a process read.
    """
    weather = view.weather
    if view.running and weather is not None and weather.visibility:
        live = await _live_visibility(server)
        if live:
            view = replace(view, weather=replace(weather, visibility=format_visibility(float(live))))
    # THE LAUNCH RECORD: which preset this mission was started with, as the node recorded it. Read
    # from the ``instances`` row (the ONE home) through the read model — never off the live server
    # object — and attached to the SAME view the weather block renders, so the label sits beside it.
    launched = readmodels.launched_preset_view(*(await launched_preset_record(server)))
    if launched is not None:
        view = replace(view, launched_preset=launched)
    extensions = await _extension_views(server) if view.running else ()
    thumbnail = view.weather.thumbnail if view.weather else ""
    return {
        # the rebuilt view (see above) — the same record the heading renders
        "server": view,
        "extensions": extensions,
        "schedule": schedule_view(server),
        # the thumbnail's URL, built from the SERVER, offered only when the mission reported a picture
        "preset_image": preset_image_path(view.name) if thumbnail else "",
        "preset_thumbnail": thumbnail,
        "bot_version": _bot_version(),
        "updated": f"{datetime.now(timezone.utc):%y-%m-%d %H:%M:%S} UTC",
        "empty": {"weather": readmodels.NO_WEATHER_MESSAGE,
                  "not_running": readmodels.NOT_RUNNING_MESSAGE},
    }


async def _render_server_detail(request: Request, name: str) -> HTMLResponse:
    """Render a server's page for *name* — the ONE body the page route and the download route share.

    Shared so the collision guard in :func:`add_mission_download_route` (a server whose own name ends
    in ``/missions/download``) can render that server's page without a second implementation of it.
    The name is resolved through :func:`dashboard.scoped_server`, so the scope and the refusal are
    identical however this was reached.
    """
    registrar = getattr(request.app.state, "webui_registrar", None)
    # THE ONE place a name becomes a server for a console READ — scoped, refusal-safe
    server = dashboard_page.scoped_server(request, name)
    server_name = readmodels.text(attr(server, "name", None)) or name

    roles = permissions.role_names_for(request)
    # THE GENERAL manager fact: what the SIDEBAR and the MISSIONS tab's scope grant read.
    manager = permissions.manages_console(request)
    # THE CONFIG TAB'S OWN MANAGER FACT: a manager of the config tab is a restricted-scope viewer
    # WITHOUT a cluster role — the same rule the write action applies.
    config_viewer = config_manager(request)
    # THE DEBUG PLUGIN FACT: read the SAME way the shell discovers a plugin's actions — from the
    # server's own node — so the Events tab is offered exactly when it can serve (never a dead tab).
    events_offered = debug_plugin_active(_reachable_log_node(request, server)
                                         or attr(server, "node", None))
    # THE MUSIC TAB'S TWO FACTS, decided ONCE: the action is registered here AND the file configures
    # a radio for THIS server. The strip and the refusal read this one answer.
    music_offered, music_reason = music_tab_gate(server)
    # THE CHAT TAB'S ONE FACT: the mission plugin is registered in this process.
    chat_offered = chat_tab_gate(server)
    allowed_tabs = tabs_for(roles, manager=manager, config_manager=config_viewer,
                            debug_plugin=events_offered,
                            scheduler_view=settings_page.scheduler_access(request, server).view,
                            music=music_offered, chat=chat_offered)
    tab = normalise_tab(request.query_params.get("tab"))
    if tab not in allowed_tabs:
        # the tab exists but this viewer may not open it: REFUSE the request, naming ITS OWN
        # requirement — never serve it hidden. The Events tab is its own case: a viewer who HOLDS
        # ``logs.view`` is refused because the plugin is off, not for lack of a capability. The
        # Music tab's is the same class: the page is open to them, the radios are what is missing,
        # so the refusal carries the gate's own sentence.
        if tab == EVENTS_TAB and permissions.allows(LOG_READ_CAPABILITY, roles):
            raise events_request_refused()
        if tab == MUSIC_TAB:
            raise music_request_refused(music_reason)
        if tab == CHAT_TAB and not chat_offered:
            # the plugin is the missing fact, not the viewer's rights: the gate's own sentence.
            raise chat_request_refused()
        raise tab_request_refused(tab)
    if tab == SCHEDULER_TAB:
        # THE WIZARD IS THE WRITE: a viewer who may read this server's plan and not write it is
        # served the landing (read-only) and refused every step, so no disabled control exists.
        step = scheduler_plan.normalise_step(request.query_params.get("step"))
        if step != scheduler_plan.SCHEDULER_LANDING and not \
                settings_page.scheduler_access(request, server).write:
            raise scheduler_write_refused()

    context = {
        "title": server_name,
        "page_title": server_name,
        "crumb": dashboard_page.crumb(CRUMB_GROUP, servers_page.SERVERS_TITLE,
                                     target=server_name),
        "server_name": server_name,
        "server": server_view(server),
        # THE STATUS POLL: the URL and the cadence the page head carries so the mark "at the top"
        # (and the Overview card's copy) keep current without a reload.
        "server_status_url": server_status_path(server_name),
        "server_status_seconds": SERVER_STATUS_SECONDS,
        "tab": tab,
        "tabs": tab_views(server_name, tab, allowed_tabs),
        "config_allowed": permissions.allows(CONFIG_CAPABILITY, roles, manager=config_viewer),
        "nav_groups": dashboard_page.nav_groups(registrar, roles,
                                                current=servers_page.SERVERS_PATH,
                                                manager=manager),
        "user": dashboard_page.identity_summary(request),
        "pills": [{"msgid": i18n._("server %(name)s"), "params": {"name": server_name},
                   "text": f"server {server_name}"}],
    }
    context.update(await _tab_context(request, server, server_name, tab))
    # no-store: this is the page a mission write returns to, and its list must be re-rendered from
    # the post-write state — never served from the browser's cache, so a stale mission list can never
    # come back. The download route shares this body for its name-collision case, so both get it.
    return HTMLResponse(i18n.render(request, CONFIG_TEMPLATE, **context),
                        headers={"Cache-Control": "no-store"})


def add_routes(router: APIRouter) -> APIRouter:
    """Add the mission-download route, the log-window route, the log-download route and the page.

    The THREE non-page routes are registered FIRST, deliberately: their paths are
    ``/fleet/{name:path}/missions/download``, ``/fleet/{name:path}/log/window`` and
    ``/fleet/{name:path}/log/download``, and the page route's ``{name:path}`` is greedy (``.*``), so
    on this router's match-in-order resolution they must be seen before the page or a real server name
    ending in one of those suffixes — and the routes' own URLs — would be swallowed by the page route.
    The reverse collision (a server's OWN page under any of those shapes) is each route's own to
    resolve.
    """
    add_mission_download_route(router)
    add_log_window_route(router)
    add_chat_stream_route(router)
    add_log_download_route(router)
    add_server_status_route(router)
    add_preset_image_route(router)
    add_mission_weather_route(router)
    add_music_tab_stream_routes(router)
    add_scheduler_hints_route(router)

    @router.get(SERVER_DETAIL_PATH, response_class=HTMLResponse, name="page-server-detail")
    async def server_detail(request: Request, name: str):
        return await _render_server_detail(request, name)

    return router


async def _tab_context(request: Request, server, server_name: str, tab: str) -> dict:
    """The data one tab renders. Every branch reads an existing read model — no new source."""
    if tab == CONFIG_TAB:
        # THE MANAGER DENY-LIST: a manager's view OMITS the denied rows (they are not built) and the
        # whole channels card, rather than offering a control the action would refuse. The same
        # declaration the actions enforce, read here for presentation only — the refusal itself stays
        # server-side, in the action.
        denied = MANAGER_DENIED if config_manager(request) else {}
        # THE COALITION FACE: the cleartext is read through the READ ACTION (it lives in the bot's
        # database, not in ``server.settings``), so the page cannot read it in-process. ``None`` (the
        # action absent or refused) leaves the view's coalition rows empty and the card unrendered.
        coalitions = await actions_page.coalition_values(request, server_name)
        view = server_config.server_config_view(
            server, servers_yaml_mtime=actions_page._servers_yaml_mtime(),
            denied=denied, channels_denied=CHANNELS_ITEM in denied,
            coalitions=coalitions)
        action = actions_page.SERVER_CONFIG_ACTIONS[0]
        channels_action = actions_page.SERVER_CHANNEL_ACTIONS[0]
        coalition_action = actions_page.SERVER_COALITION_ACTIONS[0]
        return {
            "config": view,
            "group_labels": server_config.GROUP_LABELS,
            # THE WRITE: one action, declared once, posted directly — the tab renders a form bound to
            # it. NO other path exists: no state-changing GET, no second implementation.
            "config_action_path": mount.url(action.path),
            "config_action_key": action.key,
            "config_pulse": actions_page.config_pulse(server, server_name, action.key),
            "config_available": actions_page.config_write_available(),
            "config_revision": view.revision,
            # THE CHANNELS WRITE: the bot face's OWN action, declared once, posted by its own form,
            # with its own capability; applied immediately (no state gate).
            "channels_action_path": mount.url(channels_action.path),
            "channels_action_key": channels_action.key,
            "channels_pulse": actions_page.channels_pulse(server, server_name, channels_action.key),
            "channels_available": actions_page.channels_write_available(),
            "channel_unset_value": server_config.CHANNEL_UNSET_VALUE,
            # THE COALITION WRITE: its own action, form and capability; NO pulse (no observable moves).
            "coalitions_action_path": mount.url(coalition_action.path),
            "coalitions_action_key": coalition_action.key,
            "coalitions_available": actions_page.coalitions_write_available(),
            "config_revert_field": actions_page.SERVER_CONFIG_REVERT_FIELD,
            "notice": actions_page.pop_notice(request),
            "csrf_field": session.CSRF_FIELD,
            "csrf_token": session.get_csrf_token(request),
        }
    if tab == SCHEDULER_TAB:
        # THE SERVER'S PLAN, READ-ONLY: the plugin's own merged plan plus the file's raw blocks for
        # provenance. No write, no wizard — the tab exists to be looked at.
        return await _scheduler_tab_context(request, server, server_name)
    if tab == "players":
        rows = player_views(server_name, attr(server, "players", {}) or {})
        view = readmodels.view_state(
            server_url(server_name),
            {"players": tuple(rows)},
            params=readmodels.view_params(request.query_params),
            carry={"tab": "players"})
        players_tab = server_url(server_name, tab="players")
        # THE ROWS THIS TAB RENDERS, stashed for the control builder (``actions.controls_for``) — the
        # same pattern the bans and directory pages use, so the strip describes this server's players
        # and no other server's, and an Actions column never appears over an empty table.
        request.state.player_rows = view.tables["players"].rows
        return {
            "table": view.tables["players"], "view": view,
            "search_action": players_tab,
            "search_clear": players_tab,
            "search_hidden": {"tab": "players"},
            "empty": {"players": readmodels.NO_PLAYERS_MESSAGE,
                      "players_matched": i18n._("No players match this search.")},
            # THE SAME PLAYER STRIP the dashboard's Players tab and /players draw, asked for by the
            # table this tab renders: every row here is an ACTIVE player of this server, so the map
            # answers for every one of them. ``origin`` is this page for honesty, but the page path
            # carries a parameter the origin allow-list cannot hold, so the return rides in
            # ``SERVER_PAGE_FIELD`` and is rebuilt from the RESOLVED server.
            "row_controls": actions_page.controls_for(
                request, "players", server_url(server_name),
                server_page=actions_page.SERVER_PAGE_PLAYERS),
        }
    if tab == STATISTICS_TAB:
        # THE SAME BODY the Admin-only Statistics page renders, read for THIS server. The server name
        # is the one this page resolved through the scoped source, so the tab inherits the page's
        # access decision and adds none of its own.
        return {**await statistics_page.tab_context(request, server_name),
                "style": statistics_page.STATISTICS_STYLE}
    if tab == MISSIONS_TAB:
        # THE MISSIONS LIST — read through the READ action, never off ``server.settings``. A refused
        # result (the action absent, the server unreachable, the missions dir missing) renders an
        # EXPLAINED empty state carrying the action's own sentence, never a broken page.
        result = await actions_page.mission_list(request, server_name)
        context: dict = await _missions_write_context(request, server, server_name)
        if result is None or not bool(getattr(result, "success", False)):
            message = (readmodels.text(getattr(result, "message", ""))
                       if result is not None else "")
            context.update({"missions_available": False,
                            "missions_message": message or i18n._("The mission list could not be read.")})
            return context
        data = getattr(result, "data", None)
        data = data if isinstance(data, dict) else {}
        rows = mission_rows(data, server_name)
        # THE NAME FILTER: a GET on the tab, applied to the rows BEFORE they are rendered. The list,
        # the count and the "All" box therefore describe the SAME rows — the ones on screen — and the
        # removal selection can never name a row the operator filtered away.
        query = mission_filter_text(request.query_params.get(MISSIONS_FILTER_FIELD))
        shown = filter_mission_rows(rows, query)
        if query:
            # A FILTERED LIST CANNOT BE REORDERED: a drop posts the whole new order built from the
            # rows the list holds, so reordering a subset would rewrite the rotation to that subset.
            # The grip is omitted while a filter is in force, and the tab states why.
            context["missions_drag_allowed"] = False
        context.update({
            "missions_available": True,
            "missions": shown,
            # THE DESTINATION DRIVE, measured by `list_missions` on the node that owns it: where an
            # upload lands is a fact of THIS server. Absent (`None`) when the read could not measure
            # it, and the card then draws no figure rather than an invented one.
            "missions_disk": _missions_disk(request, data.get("disk"),
                                            node_name=readmodels.text(getattr(
                                                getattr(server, "node", None), "name", ""))),
            # THE SERVER-RENDERED COUNT'S OWN TOTAL: every SHOWN row is selectable (the running row's
            # box included), so this number and the script's ``N of M`` mean the SAME thing with
            # JavaScript off.
            "missions_selectable": len(shown),
            #: THE FILTER IN FORCE, echoed into the input and the count sentence; the unfiltered TOTAL
            #: rides beside it so "3 of 12 missions" stays readable.
            "missions_filter": query,
            "missions_filtered": bool(query),
            "missions_shown": len(shown),
            "missions_total": len(rows),
        })
        return context
    if tab == MODS_TAB:
        # THE SERVER'S OWN SavedGames MODS: the body is the mods page module's shared template, which
        # owns the installed list, the state strip and the dialogs — this page only routes to it, so
        # the tab and the node's root-mods page render ONE body.
        return await mods_page.tab_context(request, server_name)
    if tab == MUSIC_TAB:
        # THE SERVER'S OWN RADIOS: read through the music plugin's ACTION (never off the file here —
        # the service is the ONE reader of its own configuration), with the writes declared in
        # ``pages/actions.py`` posting to their own routes.
        return await _music_tab_context(request, server_name)
    if tab == CHAT_TAB:
        # THE GAME CHAT: the mission plugin's JSONL history, filtered by the URL's two fields.
        return await _chat_tab_context(request, server, server_name,
                                       readmodels.text(request.query_params.get("who")),
                                       readmodels.text(request.query_params.get("q")))
    if tab == LOG_TAB:
        # THE SERVER'S OWN DCS LOG: the config-driven path and the initial TAIL, read as a
        # BOUNDED window. Failures render their own sentence, never a blank panel.
        return await _log_tab_context(request, server, server_name)
    if tab == EVENTS_TAB:
        # THE DEBUG PLUGIN'S events.log: the same presentation as the log tab, selected by
        # ``which=events`` on the shared window route; downloads limited to its two files.
        return await _log_tab_context(request, server, server_name, which=dcs_log.EVENTS_WHICH)
    # overview: the tab renders the server's own facts off the shared ServerView the heading already
    # reads, plus the three reads that are NOT in it (the extension render, the live fog reading and
    # the scheduler's plan) and the honest empty-state copy.
    return await _overview_context(request, server, server_view(server))


async def _music_tab_context(request: Request, server_name: str) -> dict:
    """The Music tab's data: this server's radios and the playlists a radio can be pointed at.

    ONE read per fact, both through the music plugin's own ACTIONS (``get_music_radios`` for the
    radios — settings, state and current track, the state and the track read off the live radio
    object and the track's tags out of the node's library — and ``list_music_playlists`` for the
    assignment's choices). A refused read renders its own sentence rather than a broken card, and a
    playlist list that cannot be read simply offers no pick: the page never invents a playlist name.

    THE PLAYERS ARE THE OVERVIEW'S OWN CARDS: every radio goes through
    :func:`pages.music.radio_cards`, i.e. the ONE builder whose output ``_music_player.html`` draws, so
    the tab and ``/music`` cannot show two different players. The tab adds the two facts that are its
    own: no origin field (the tab IS the transport write's default destination) and the playlist link
    only for a viewer who may open the editor.

    The WRITE fact is one predicate (``music.control``), the SAME one the three routes are gated with,
    so a viewer who may not drive a radio is shown the players and no control at all.
    """
    ctx = actions_page.context_for(request)
    roles = permissions.role_names_for(request)
    manager = permissions.manages_console(request)
    result = await read_action(MUSIC_READ_ACTION, ctx, server_name=server_name)
    playlists = await read_action(actions_page.MUSIC_PLAYLIST_ACTION, ctx)
    radios = [dict(entry, server=server_name)
              for entry in ((getattr(result, "data", None) or {}).get("radios") or [])
              if isinstance(entry, dict)]
    listed = list((getattr(playlists, "data", None) or {}).get("playlists") or [])
    playlists_ok = bool(getattr(playlists, "success", False))
    vocabulary = music_vocabulary()
    music_page = music_page_module()
    available = bool(getattr(result, "success", False))
    may_control = (permissions.allows(actions_page.MUSIC_CONTROL_CAPABILITY, roles, manager=manager)
                   and action_available("control_radio"))
    return {
        "music_available": available,
        "music_message": readmodels.text(getattr(result, "message", "")) or i18n._(
            "The radios of this server could not be read."),
        "music_radios": music_page.radio_cards(
            radios, token=session.get_csrf_token(request), may_control=may_control,
            origin="", may_open_playlist=music_view_allowed(roles)),
        # THE LIVE PLAYER: the swap target, and the stream only while it can actually be watched —
        # a failed read leaves a page complete on load, and a viewer without ``music.view`` may not
        # open the stream its own rights do not cover.
        "music_target": MUSIC_TAB_TARGET,
        "live": (music_tab_live(request, server_name)
                 if available and music_view_allowed(roles) else None),
        "music_playlists": [readmodels.text(row.get("name")) for row in listed
                            if readmodels.text(row.get("name"))] if playlists_ok else [],
        "music_playlists_message": "" if playlists_ok else (
            readmodels.text(getattr(playlists, "message", ""))
            or i18n._("The playlists could not be read.")),
        "music_can_control": may_control,
        "music_server_name": server_name,
        "music_playlist_path": mount.url(actions_page.MUSIC_PLAYLIST_PATH),
        "music_settings_path": mount.url(actions_page.MUSIC_SETTINGS_PATH),
        "music_server_field": actions_page.SERVER_CONFIG_FIELD,
        "music_radio_field": actions_page.MUSIC_RADIO_FIELD,
        "music_playlist_field": actions_page.MUSIC_PLAYLIST_FIELD,
        "music_modulations": vocabulary["modulations"],
        "music_coalitions": vocabulary["coalitions"],
        "music_playlist_url": music_playlist_url,
        "music_can_edit": music_view_allowed(roles),
        "notice": actions_page.pop_notice(request),
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
    }


# ── the Music tab's live player ───────────────────────────────────────────

def music_tab_stream_path(server_name: str) -> str:
    """The URL of *server_name*'s music stream — the name as ONE percent-encoded segment."""
    return mount.url(f"/api/server/{quote(readmodels.text(server_name), safe='')}/music/stream")


def music_tab_fragments_path(server_name: str) -> str:
    """The URL of *server_name*'s music fragments — the polling fallback of the same region."""
    return mount.url(f"/api/server/{quote(readmodels.text(server_name), safe='')}/music/fragments")


def music_tab_live(request: Request, server_name: str) -> dict | None:
    """The ``live`` context ``base.html`` reads, or ``None`` when this tab cannot be live.

    ``None`` while the console's live updates are off: the tab is then complete on load and loads no
    script. The switch and the client cap are the console's own (one place decides whether the console
    streams at all); only the interval is the music page's.
    """
    if not live_page.dashboard_config(request.app).enabled:
        return None
    return {"stream": music_tab_stream_path(server_name),
            "fragments": music_tab_fragments_path(server_name)}


def refuse_without_music_view(request: Request) -> None:
    """Refuse a caller without ``music.view`` BEFORE any generator exists.

    A refusal raised inside a ``StreamingResponse`` body arrives AFTER the headers, i.e. as a broken
    stream instead of the 403 the caller can read — and an EventSource would retry forever. The
    wording is the access gate's own, so a crafted call and a refused page say one sentence.
    """
    music_page_module().refuse_without_view(request)


async def music_tab_fragment(request: Request, server_name: str) -> dict[str, str]:
    """The player region of ONE tab render: the cards, from the ONE builder and the ONE partial.

    An EMPTY mapping when the radios cannot be read: a tick that has nothing to say sends no target, so
    the page keeps the cards it drew rather than having them blanked by a failed read.
    """
    ctx = actions_page.context_for(request)
    result = await read_action(MUSIC_READ_ACTION, ctx, server_name=server_name)
    if not getattr(result, "success", False):
        log.debug("Music tab of '%s': the radios could not be read (%s)", server_name,
                  readmodels.text(getattr(result, "message", "")))
        return {}
    roles = permissions.role_names_for(request)
    radios = [dict(entry, server=server_name)
              for entry in ((getattr(result, "data", None) or {}).get("radios") or [])
              if isinstance(entry, dict)]
    cards = music_page_module().radio_cards(
        radios, token=session.get_csrf_token(request),
        may_control=(permissions.allows(actions_page.MUSIC_CONTROL_CAPABILITY, roles,
                                        manager=permissions.manages_console(request))
                     and action_available("control_radio")),
        origin="", may_open_playlist=music_view_allowed(roles))
    return {MUSIC_TAB_TARGET: "".join(
        i18n.render_fragment(request, music_page_module().PLAYER_TEMPLATE, card=card)
        for card in cards)}


def music_tab_render_for(request: Request, server_name: str):
    """The fragment renderer of ONE connection: the player region, rebuilt from scratch per tick.

    Rebuilt, so a tick re-reads the radios and re-decides every control from the caller's own rights —
    a viewer whose ``music.control`` is revoked mid-stream loses the strip at the next tick.
    """
    async def render() -> dict[str, str]:
        return await music_tab_fragment(request, server_name)

    return render


def music_tab_event_stream(request: Request, server_name: str):
    """The SSE generator of one connection: the player region, at the music cadence.

    BOTH gates run before the generator exists: ``music.view`` (the access gate's own sentence) and
    the SERVER'S OWN SCOPE, resolved through the scoped source the page rendered from — so a name the
    caller cannot see cannot be streamed, and the refusal is the console's 403/404 rather than a
    stream that dies on its first frame.
    """
    refuse_without_music_view(request)
    dashboard_page.scoped_server(request, server_name)
    return live_page.stream_frames(render=music_tab_render_for(request, server_name),
                                   config=music_page_module().music_live_config(request.app),
                                   registry=live_page.get_registry(
                                       request.app, live_page.dashboard_config(request.app)))


def add_music_tab_stream_routes(router: APIRouter) -> APIRouter:
    """Add the Music tab's two live endpoints (``GET``), each gated as the tab itself is.

    The tab declares no capability of its own — the page already resolved this server through the
    scoped source — but a STREAM outlives that render, so the two doors re-run both halves: the music
    area's ``music.view`` and the server's own scope, before anything is generated.
    """
    @router.get(MUSIC_TAB_STREAM_PATH, name="music-tab-stream", response_class=StreamingResponse)
    async def music_tab_stream(request: Request, name: str):
        return StreamingResponse(music_tab_event_stream(request, name),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    @router.get(MUSIC_TAB_FRAGMENTS_PATH, name="music-tab-fragments")
    async def music_tab_fragments(request: Request, name: str):
        refuse_without_music_view(request)
        dashboard_page.scoped_server(request, name)
        return JSONResponse(await music_tab_fragment(request, name),
                            headers={"Cache-Control": "no-store"})

    return router


async def _missions_write_context(request: Request, server, server_name: str) -> dict:
    """The WRITE surface of the Missions tab: which controls this viewer may use, and their data.

    ONE predicate per write (:func:`permissions.allows`, the SAME one the route's gate runs) ANDed
    with the ``action_available`` fact (the plugin's action is registered in this process), so a
    control is OMITTED — never drawn disabled — when the viewer may not use it or the installation
    cannot perform it. The scope is applied by the route (``resolve_scoped_server``); this decides
    presentation only. The ADD picker is read through the action, and only when the Add control is
    offered — a viewer without ``missions.add`` never triggers the read.
    """
    roles = permissions.role_names_for(request)
    manager = permissions.manages_console(request)

    def allowed(capability: str, kind: str) -> bool:
        return (permissions.allows(capability, roles, manager=manager)
                and actions_page.mission_write_available(kind))

    add_allowed = allowed(actions_page.MISSIONS_ADD_CAPABILITY, "add")
    load_allowed = allowed(actions_page.MISSIONS_LOAD_CAPABILITY, "load")
    activate_allowed = allowed(actions_page.MISSIONS_ACTIVATE_CAPABILITY, "activate")
    upload_allowed = allowed(actions_page.MISSIONS_UPLOAD_CAPABILITY, "upload")
    state = actions_page.state_of(getattr(server, "status", None))
    # THE OFFLINE-ONLY WRITE: move up/down. Its control is offered only while the DCS process is
    # DOWN (``MISSION_LIST_OFFLINE_STATES``), because a file write made while it is up is reverted —
    # the tab states the reason where it omits the pair, and the action refuses a POST outside those
    # states too.
    reorder_capable = allowed(actions_page.MISSIONS_REORDER_CAPABILITY, "reorder")
    offline = state in actions_page.MISSION_LIST_OFFLINE_STATES
    # THE BULK REMOVE'S OWN GATE: every state except ``LOADING``. It is the ROW's delete,
    # repeated, so it follows the bot's own per-mission gate — the tab offers the selection AND its
    # bar in every state but ``LOADING``, and states the action's own refusal there (never the
    # offline-only sentence, which belongs to the move pair alone).
    delete_bulk_capable = allowed(actions_page.MISSIONS_DELETE_CAPABILITY, "delete_bulk")
    bulk_allowed = delete_bulk_capable and state in actions_page.MISSIONS_BULK_DELETE_STATES
    picker: list = []
    if add_allowed:
        found = await actions_page.addable_missions(request, server_name)
        if found is not None and bool(getattr(found, "success", False)):
            data = getattr(found, "data", None) or {}
            picker = list(data.get("missions") or []) if isinstance(data, dict) else []
    return {
        "missions_server_field": actions_page.SERVER_CONFIG_FIELD,
        "missions_server": server_name,
        "missions_field": actions_page.MISSION_FIELD,
        "missions_add_path": mount.url(actions_page.MISSIONS_ADD_PATH),
        "missions_load_path": mount.url(actions_page.MISSIONS_LOAD_PATH),
        "missions_activate_path": mount.url(actions_page.MISSIONS_ACTIVATE_PATH),
        "missions_upload_path": mount.url(actions_page.MISSIONS_UPLOAD_PATH),
        "missions_tab_url": server_url(server_name, tab=MISSIONS_TAB),
        #: THE FILTER FORM'S TARGET: the page's OWN path, without a query. A GET form REPLACES the
        #: action's query string, so the tab rides as a hidden field instead — and the tab URL above
        #: is what "Clear" links to, which drops the filter along with the selection.
        "missions_page_url": server_url(server_name),
        "missions_filter_field": MISSIONS_FILTER_FIELD,
        #: THE REORDER'S SECOND REASON: the grip is omitted while a filter is in force, because a drop
        #: posts the order of the rows the list holds. Stated where the grips are absent, like the
        #: offline-only sentence beside it.
        "missions_filter_reorder_reason": i18n._(
            "Reordering is only offered on the full list — clear the filter to drag rows."),
        #: the DIALOG path suffix (``/confirm``): the ADD opener and the selection bar post to
        #: ``<path><suffix>``, which RENDERS the console's one dialog component (``confirm.html``)
        #: rather than performing the write — the picker/load choice and the delete-file choice are
        #: made there (``pages/actions._mission_confirm_handler``).
        "missions_confirm_suffix": actions_page.CONFIRM_SUFFIX,
        "missions_add_allowed": add_allowed,
        # the Load control is offered only where ``load_mission`` accepts the state
        "missions_load_allowed": load_allowed and state in ("RUNNING", "PAUSED", "STOPPED"),
        #: THE LOAD CONTROL'S HONEST WORDING, state-dependent: at ``STOPPED`` a load ALSO becomes the
        #: start mission (the bot's ``loadMission`` sets ``listStartIndex`` and starts the server); in
        #: ``RUNNING``/``PAUSED`` it only loads now and the start index is untouched (``Set as start``
        #: is what moves that). The tab picks its per-row Load title off this fact.
        "missions_load_sets_start": state in actions_page.MISSION_LOAD_SETS_START_STATES,
        # the ``Set as start`` control is offered in every state but ``LOADING`` (the action refuses
        # that one, where the write would be silently reverted)
        "missions_activate_allowed": activate_allowed
        and state in actions_page.MISSIONS_ACTIVATE_STATES,
        #: The activate CAPABILITY alone (ignoring the state) and the state that blocks the whole
        #: selection, so the bar's omission in ``LOADING`` is spoken in the ACTIVATE action's OWN
        #: sentence rather than the removal's — never a second copy of the per-state rule.
        "missions_activate_capable": activate_allowed,
        "missions_activate_reason": actions_page.MISSION_ACTIVE_LOADING_REFUSAL,
        "missions_select_blocked": state not in actions_page.MISSIONS_BULK_DELETE_STATES,
        #: THE BAR'S START REASON: the sentence the activate route refuses a selection that is
        #: not exactly one mission with. Rendered onto the bar's button as ``data-sel-why`` so the
        #: client script states the SAME wording in the count when the tick is none or several — never
        #: a second copy of the rule written in JavaScript.
        "missions_activate_why": actions_page.MISSIONS_ACTIVATE_SELECTION_REFUSAL,
        # THE UPLOAD: offered only in the states DCS is not writing ``serverSettings.lua`` itself
        # (``MISSIONS_UPLOAD_STATES``), so an uploaded mission cannot land in a settings write DCS
        # overwrites. The CAPABILITY alone rides beside it, so the card's omission in a busy state is
        # spoken in the upload's OWN sentence rather than drawn as a capability problem — the shape
        # ``missions_activate_capable`` / ``missions_activate_reason`` already uses.
        "missions_upload_allowed": upload_allowed
        and state in actions_page.MISSIONS_UPLOAD_STATES,
        "missions_upload_capable": upload_allowed,
        "missions_upload_reason": actions_page.MISSIONS_UPLOAD_BUSY_REFUSAL,
        # THE ORDER CONTROL: the row's grip. Its path is the one the drop posts to, and its gate is
        # the offline one — a write made while DCS is up is reverted — so ``missions_drag_allowed``
        # carries capability + process down, and the tab states the reason where the grip is absent.
        "missions_reorder_path": mount.url(actions_page.MISSIONS_REORDER_PATH),
        #: THE DROP'S FIELD: the whole new order, one value per row.
        "missions_order_field": actions_page.MISSION_ORDER_FIELD,
        "missions_drag_allowed": reorder_capable and offline,
        # THE STALE-PAGE COMPANION: the field each row posts beside its 1-based index, carrying the
        # row's LOGICAL name ("<index>=<name>") so a write whose list changed since render is refused.
        "missions_name_field": actions_page.MISSION_NAME_FIELD,
        "missions_reorder_capable": reorder_capable,
        "missions_delete_bulk_path": mount.url(actions_page.MISSIONS_BULK_DELETE_PATH),
        "missions_delete_bulk_dialog": (mount.url(actions_page.MISSIONS_BULK_DELETE_PATH)
                                        + actions_page.CONFIRM_SUFFIX),
        "missions_delete_bulk_capable": delete_bulk_capable,
        # THE SELECTION AND ITS BAR: present in every state but ``LOADING`` (``bulk_allowed``), the
        # reason stated where they are absent — the action's OWN refusal sentence, not the move's.
        "missions_select_allowed": bulk_allowed,
        "missions_delete_bulk_reason": actions_page.MISSION_DELETE_LOADING_REFUSAL,
        "missions_offline": offline,
        "missions_offline_reason": actions_page.MISSION_LIST_OFFLINE_ONLY,
        "missions_picker": picker,
        "missions_can_add": bool(picker),
        #: THE DESTINATION DRIVE'S FIGURE (``{drive, free, total, text, warn}``), filled by the
        #: tab's read and ``None`` otherwise — the upload card draws the line only when it is there.
        "missions_disk": None,
        "missions_write_available": actions_page.missions_write_available(),
        "notice": actions_page.pop_notice(request),
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
    }
