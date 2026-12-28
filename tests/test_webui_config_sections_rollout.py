"""The section-title and index rollout across the converted service/plugin schemas.

Every converted schema titles its top-level fields (`name:` on the rule) so the scoped config page
draws one collapsible section per group. Six of them also ask for the section index (`class:
'index'` on the map holding the fields). The shared `commands`/`chat_commands` blocks are titled
`Discord commands` beside their `include:`.

The section ORDER is the order a title first appears in the schema's existing mapping (what
`configgen.grouped` produces); field order inside every mapping is untouched. Two schemas list a
section earlier here than their field order yields: `cloud` starts with `Ban lists` (banlist is its
first field) and `voting` starts with `Options` (options is its first field).

The catalogs are GENERATED from the schemas, so every new title must be translated in all nine
compiled `.mo` files.
"""
from __future__ import annotations

import gettext
import re
from pathlib import Path

import pytest

from conftest import asgi_client
from services.webservice import configgen, scopes
from services.webservice.pages import settings as settings_page
from test_webui_dashboard import _login
from test_webui_settings_scope import _app, node_data, scope_dir  # noqa: F401  (fixtures)

_REPO = Path(__file__).resolve().parents[1]

#: the schemas that ask for the section index (`class: 'index'`)
INDEXED = {
    "plugins/tournament/schemas/tournament_schema.yaml",
    "services/webservice/schemas/webservice_schema.yaml",
    "plugins/punishment/schemas/punishment_schema.yaml",
    "plugins/flightplan/schemas/flightplan_schema.yaml",
    "plugins/logistics/schemas/logistics_schema.yaml",
    "plugins/creditsystem/schemas/creditsystem_schema.yaml",
}

#: fields that sit at the schema root (beside DEFAULT), never inside the classed map - so the index
#: flag cannot reach them (see `configgen._indexed`)
ROOT_LITERALS = {"commands", "chat_commands"}

#: path -> sections in the order the page draws them, each (title, fields in that section)
GROUPINGS = {
    "plugins/tournament/schemas/tournament_schema.yaml": [
        ("General", ["enabled", "use_signup_form", "match_generation", "coalition_passwords", "balance_multiplier"]),
        ("Match flow", ["autostart_matches", "auto_join", "delayed_start", "time_to_choose", "remove_on_death",
                        "sudden_death", "allow_exports", "events"]),
        ("Mission", ["mission"]),
        ("Presets", ["presets"]),
        ("Discord", ["channels"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
    "services/radar/schemas/radar_schema.yaml": [
        ("Reading", ["enabled", "sample_hz", "host", "port"]),
        ("Publishing", ["publish_hz", "keyframe_ticks", "trail_samples", "trail_seconds", "stream_clients",
                        "viewers", "weapons", "type_names"]),
        ("Map tiles", ["theatre_assets", "auto_bake", "tiles_source", "packs_url"]),
    ],
    "services/bot/schemas/bot_schema.yaml": [
        ("Discord connection", ["no_discord", "token", "owner", "privileged_intents", "audit_log", "proxy",
                                "discord_status"]),
        ("Members and roles", ["automatch", "autorole", "channels", "greeting_dm", "roles"]),
        ("Moderation", ["autoban", "no_dcs_autoban", "message_ban", "message_autodelete"]),
        ("Reports", ["reports"]),
    ],
    "services/webservice/schemas/webservice_schema.yaml": [
        ("Server", ["debug", "access_log", "fail_log", "listen", "port", "frontend", "log_level"]),
        ("Database", ["db_pool_min", "db_pool_max", "db_pool_timeout", "db_statement_timeout"]),
        ("Console pages", ["dashboard", "players"]),
        ("Session and access", ["session", "access"]),
        ("Public sites", ["sites"]),
        ("Sign-in", ["auth"]),
    ],
    "plugins/cloud/schemas/cloud_schema.yaml": [
        # `banlist` is the first field of the mapping, so its section comes first
        ("Ban lists", ["banlist", "dcs-ban", "discord-ban", "watchlist_only", "troublemakers"]),
        ("Cloud connection", ["host", "port", "protocol", "use_proxy", "token"]),
        ("Telemetry", ["register", "upload_errors"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
    "plugins/punishment/schemas/punishment_schema.yaml": [
        ("Server", ["enabled", "channel"]),
        ("Windows", ["reslot_window", "survival_window", "csar_timeout", "repair_timeout", "forgive"]),
        ("Penalties", ["penalties", "punishments", "flightHoursWeight", "decay"]),
        ("Exemptions", ["exemptions"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
    "plugins/flightplan/schemas/flightplan_schema.yaml": [
        ("Server", ["enabled", "status_channel", "ping_role"]),
        ("Discord posts", ["publish_on_file", "publish_on_activate", "publish_on_complete", "publish_on_cancel"]),
        ("Flight plan rules", ["stale_hours", "auto_cancel_stale", "marker_timeout"]),
        ("OpenAIP", ["openaip"]),
        ("Lifecycle", ["auto_lifecycle"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
    "plugins/competitive/schemas/competitive_schema.yaml": [
        ("General", ["enabled", "silent"]),
        ("Match rules", ["join_on", "win_on", "win_on_noshow", "end_mission", "delayed_start", "kick_on_death",
                         "kick_time", "credit_on_leave"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
    "plugins/funkman/schemas/funkman_schema.yaml": [
        ("Installation", ["install", "IMAGEPATH"]),
        ("Channels", ["CHANNELID_MAIN", "CHANNELID_RANGE", "CHANNELID_AIRBOSS"]),
        ("Range boards", ["strafe_board", "strafe_channel", "bomb_board", "bomb_channel"]),
        ("Messages", ["message_autodelete"]),
    ],
    "plugins/logistics/schemas/logistics_schema.yaml": [
        ("Server", ["enabled", "status_channel", "ping_role"]),
        ("Discord posts", ["publish_on_create", "publish_on_assign", "publish_on_complete", "publish_on_abandon",
                           "publish_on_cancel"]),
        ("Map markers", ["marker_timeout", "markers"]),
        ("Tasks", ["delivery", "tasks", "permissions"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
    "plugins/greenieboard/schemas/greenieboard_schema.yaml": [
        ("Board", ["num_landings", "num_rows", "theme", "landings_rtl", "persistent_board", "persistent_channel",
                   "squadrons"]),
        ("Grading", ["grades", "min_flight_time", "credits"]),
        ("Integrations", ["Moose.AIRBOSS", "FunkMan"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
    "plugins/voting/schemas/voting_schema.yaml": [
        # `options` is the first field of the mapping, so its section comes first
        ("Options", ["options"]),
        ("Voting rules", ["creator", "voter", "mission_time", "time", "reminder", "voting_threshold",
                          "voting_rule", "credits"]),
        ("Messages", ["welcome_message"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
    "plugins/creditsystem/schemas/creditsystem_schema.yaml": [
        ("Points", ["initial_points", "max_points", "multiplier", "points_on_rtb", "points_per_kill"]),
        ("Squadrons", ["squadron_credits", "squadron"]),
        ("Messages and roles", ["messages", "achievements"]),
        ("Leaderboard", ["leaderboard"]),
        ("Discord commands", ["commands", "chat_commands"]),
    ],
}

#: the section titles introduced by this rollout (the ones the catalogs had to gain)
NEW_TITLES = [
    "Ban lists", "Board", "Channels", "Cloud connection", "Console pages", "Database", "Discord",
    "Discord commands", "Discord connection", "Discord posts", "Exemptions", "Flight plan rules", "General",
    "Grading", "Installation", "Integrations", "Leaderboard", "Lifecycle", "Map markers", "Map tiles",
    "Match flow", "Match rules", "Members and roles", "Messages", "Messages and roles", "Mission",
    "Moderation", "OpenAIP", "Options", "Penalties", "Points", "Presets", "Public sites", "Publishing",
    "Range boards", "Reading", "Reports", "Session and access", "Sign-in", "Squadrons", "Tasks", "Telemetry",
    "Voting rules", "Windows",
]

#: titles that are the same string in the language on purpose (a name or a genuine cognate)
COGNATES = {"Discord", "OpenAIP"}
COGNATES_BY_LANG = {
    "de": {"Board", "Server", "Mission", "Moderation", "Installation", "Presets"},
    "es": {"General"},
    "fr": {"Mission", "Options", "Points", "Messages", "Installation", "Exemptions"},
    "it": {"Server", "Database"},
}

LANGUAGES = ["cn", "de", "es", "fr", "it", "pl", "pt", "ru", "tr"]


def _default_scope(rel: str):
    tree = configgen.describe(configgen.load_schema(_REPO / rel))
    return scopes.build_scopes(tree, {}, ())[0]


@pytest.mark.parametrize("rel", sorted(GROUPINGS))
def test_every_top_level_field_is_grouped_and_sections_match_the_pick(rel):
    scope = _default_scope(rel)
    assert scope["label"] == "DEFAULT"
    plain = [field.key for field in scope["fields"] if not field.group]
    assert plain == [], f"{rel}: fields without a section: {plain}"

    groups = configgen.grouped(scope["fields"], frozenset(), [])
    actual = [(group["title"], frozenset(field.key for field in group["fields"])) for group in groups]
    expected = [(title, frozenset(fields)) for title, fields in GROUPINGS[rel]]
    assert [title for title, _ in actual] == [title for title, _ in expected], \
        f"{rel}: section order {[t for t, _ in actual]}"
    assert actual == expected, f"{rel}: sections differ from the pick"


@pytest.mark.parametrize("rel", sorted(GROUPINGS) + ["plugins/foothold/schemas/foothold_schema.yaml"])
def test_the_index_flag_marks_only_the_fields_under_the_classed_map(rel):
    scope = _default_scope(rel)
    indexed = rel in INDEXED or rel.endswith("foothold_schema.yaml")
    for field in scope["fields"]:
        expected = indexed and field.key not in ROOT_LITERALS
        assert field.indexed is expected, \
            f"{rel}: {field.key!r} indexed={field.indexed}, expected {expected}"
    assert any(field.indexed for field in scope["fields"]) == indexed


def test_foothold_shared_blocks_join_the_discord_commands_section():
    scope = _default_scope("plugins/foothold/schemas/foothold_schema.yaml")
    groups = {field.key: field.group for field in scope["fields"]}
    assert groups["commands"] == "Discord commands"
    assert groups["chat_commands"] == "Discord commands"


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_new_title_is_translated_in_the_compiled_catalog(language):
    path = _REPO / "locale" / language / "LC_MESSAGES" / "schema.mo"
    with path.open("rb") as handle:
        translator = gettext.GNUTranslations(handle)
    cognates = COGNATES | COGNATES_BY_LANG.get(language, set())
    untranslated = []
    for title in NEW_TITLES:
        served = translator.gettext(title)
        assert served, f"{language}: empty translation for {title!r}"
        if served == title and title not in cognates:
            untranslated.append(title)
    assert untranslated == [], f"{language}: titles served untranslated: {untranslated}"


@pytest.mark.asyncio
async def test_converted_plugin_and_service_pages_render_sections_and_index(scope_dir, node_data):  # noqa: F811
    (scope_dir / "plugins" / "tournament.yaml").write_text(
        "DEFAULT:\n  enabled: true\n  match_generation: standard\n", encoding="utf-8")
    (scope_dir / "services" / "webservice.yaml").write_text(
        "DEFAULT:\n  debug: false\n  port: 9876\n", encoding="utf-8")
    async with asgi_client(_app(scope_dir)) as client:
        await _login(client, username="staff")
        plugin = (await client.get(settings_page.SETTINGS_FILE_PATH.format(
            kind="plugin", name="tournament"))).text
        service = (await client.get(settings_page.SETTINGS_FILE_PATH.format(
            kind="service", name="webservice"))).text

    for page, rel in (
        (plugin, "plugins/tournament/schemas/tournament_schema.yaml"),
        (service, "services/webservice/schemas/webservice_schema.yaml"),
    ):
        assert "st-group" in page, f"{rel}: no collapsible section rendered"
        titles = re.findall(r'<span class="gt">([^<]+)</span>', page)
        assert titles == [title for title, _ in GROUPINGS[rel]], f"{rel}: DOM section order {titles}"
        index = re.search(r'<nav class="cfg-nav st-index".*?</nav>', page, re.S)
        assert index is not None, f"{rel}: an indexed schema rendered no index nav"
        assert re.findall(r">([^<>\n]+)</a>", index.group(0)) == titles
