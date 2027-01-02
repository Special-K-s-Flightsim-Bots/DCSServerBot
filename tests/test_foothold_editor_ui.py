"""Foothold editor parity: choices, flattened records, row conditions, value tables,
buckets, sideMultiplier tuples, weapon catalog parsing and the shipped script syntax.

All fixtures are synthetic (never the GPL sample). The weapon catalog fetch is stubbed:
no test touches the network.
"""
from __future__ import annotations

import html
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import asgi_client, ensure_playwright_browser, stub_identity
from plugins.foothold import configdoc, configrules, releases, weaponcatalog
from plugins.foothold import webui as foothold_page
from test_webui_foothold import Seam, _app, _cluster, _mission, _Form  # noqa: F401
from test_webui_write_pause import config_dir, sign_in  # noqa: F401

_RAW_FIXTURE = '''\
-- Foothold release: v6.7.2
-- Foothold mission version: v6.7.2
-- Foothold map: Afghanistan

-- ============================================================================
-- Mission options
-- ============================================================================

Era = "Modern"

FootholdLocale = "EN"

-- @gui label="Capability difficulty" disabledWhen="PvP:true"
CapDifficulty = "medium"

-- Controls whether SAM groups are hidden on MFDs.
-- Valid values only: false | true | "random"
-- "random" = 50% chance hidden on each spawn
HideSAMOnMFD = "random" -- if random, use "random" (string)

-- Valid: "Average", "Good", "High", "Excellent", "Random" (case-insensitive).
RedAiGroundSkill = "Excellent" -- AI skill used for spawned RED zone ground defenses.

-- @gui disabledWhen="PvP:true"
CasDifficulty = "medium"

-- @gui label="PvP"
PvP = false

-- @gui label="PvP killable AWACS"
PvEKillableAwacs = false

-- ============================================================================
-- Message Of The Day
-- ============================================================================

-- Shows one server message to all players.
MessageOfTheDay = {
    enabled = false, -- Set to true to show this message.
    durationSec = 15, -- How long the message stays on screen.
    intervalSec = 1800, -- How often the message repeats.
    text =
[[Welcome to our server.

Please join us.]],
}

-- ============================================================================
-- Frequencies
-- ============================================================================

-- @gui label="AWACS frequencies"
AWACSRadioFrequencies = {
    ["Blue AWACS 1"] = 251, -- Blue primary
    ["Blue AWACS 2"] = 252,
    -- @gui visibleWhen="PvP:true"
    ["Red AWACS 1"] = 253,
    -- @gui visibleWhen="PvP:true"
    ["Red AWACS 2"] = 254,
}

-- ============================================================================
-- Testing
-- ============================================================================

-- @gui label="Condition rows"
ConditionRows = {
    -- @gui visibleWhen="PvP|PvEKillableAwacs:true"
    ["Alt"] = 1,
    -- @gui disabledWhen="PvEKillableAwacs|PvP:true"
    ["DisabledAlt"] = 2,
    ["Plain"] = 3,
}

-- ============================================================================
-- Difficulty
-- ============================================================================

-- @gui label="AI Spawn Speed Scaling" editor="sideMultiplier" min="0.10" max="5.00" step="0.05"
GlobalSettings.difficultyScaling = { [1]=1.0, [2]=1.0 }

-- @gui label="Blue AI"
AIEN.config.blueAI = true

-- ============================================================================
-- Shop / Rewards
-- ============================================================================

-- @gui label="Shop prices" rowLabel="comment"
ShopPrices = {
    smoke = 20, -- Smoke markers
}

-- @gui label="Shop ranks" rowLabel="comment"
ShopRankRequirements = {
    smoke = 1, -- Smoke markers
    jtac = 2, -- JTAC
}

-- ============================================================================
-- CTLD
-- ============================================================================

-- @gui label="CTLD Items" editor="linkedTable" fields="self.available:Available:boolean:true|self.price:Price:number:0|self.reqRank:Rank:number:0|MAX_AT_SPAWN:Max saved:number" installPolicy="mergeRows" rowLabel="comment"
CTLDPrices = {
  ["Engineer soldier"] = { available = true, price = 50, reqRank = 1 }, -- Blue Engineer soldier
}

-- @gui label="Carrier radios" editor="linkedTable" fields="self.tacan:TACAN:number|ShopPrices:Price:number"
CarrierRadios = {
  ["CVN-72"] = { tacan = 72 },
}

-- @gui label="Cross linked" editor="linkedTable" fields="ShopPrices:Price:number|ShopRankRequirements:Rank:number"
CrossLinked = {
  ["smoke"] = true,
}

-- ============================================================================
-- Aircraft / Weapons
-- ============================================================================

-- @gui label="Forbidden Weapons All Eras" editor="bucket" activeLabel="Forbidden"
ForbiddWeaponsInAllEra = {
    "weapons.bombs.RN-24", -- Nukes for the Mig-21
    "weapons.bombs.OLD", -- retire me
    -- "weapons.missiles.AIM_120",
}
'''

FIXTURE = _RAW_FIXTURE.replace("\n", "\r\n")
FIXTURE_PVP = FIXTURE.replace("PvP = false", "PvP = true", 1)
CATALOG = ("weapons.missiles.AIM_120", "weapons.bombs.GBU_38")

requires_node = pytest.mark.skipif(shutil.which("node") is None,
                                   reason="node is not installed: the shipped script cannot be run")


def _doc(text: str = FIXTURE):
    return configdoc.parse(text)


def _save(text: str, data: dict) -> str:
    out, errors = foothold_page._apply_form(configdoc.parse(text), _Form(data))
    assert errors == [], errors
    syntax = configdoc.check_syntax(out)
    assert syntax.ok, syntax.error
    return out


@pytest.fixture
def stub_catalog(monkeypatch):
    calls: list[str] = []

    async def fake_load(tag):
        calls.append(tag)
        return CATALOG

    monkeypatch.setattr(foothold_page.weaponcatalog, "load", fake_load)

    async def fake_load_latest():
        return CATALOG

    monkeypatch.setattr(foothold_page.weaponcatalog, "load_latest", fake_load_latest)
    return calls


async def _render(config_dir, monkeypatch, text, *, catalog=CATALOG):
    seam = Seam()
    seam.text = text
    seam.install(monkeypatch)

    async def fake_load(tag):
        return catalog

    async def fake_load_latest():
        return catalog

    monkeypatch.setattr(foothold_page.weaponcatalog, "load", fake_load)
    monkeypatch.setattr(foothold_page.weaponcatalog, "load_latest", fake_load_latest)
    a, b = _cluster()
    seam.missions_by_server[a.name] = [_mission()]
    app = _app(config_dir, [a, b])
    stub_identity({"Admin"})
    async with asgi_client(app) as http:
        page = await http.get(
            foothold_page.EDITOR_PATH
            + f"?server={a.name}&mission=Foothold Afghanistan v6.7.2.miz")
    assert page.status_code == 200, page.text[:600]
    return page


def _select_options(raw: str, name: str) -> list[tuple[str, bool, str]]:
    match = re.search(r'<select[^>]*name="%s"[^>]*>(.*?)</select>' % re.escape(name), raw, re.S)
    assert match, f"no <select> for {name}"
    options = []
    for value, attrs, label in re.findall(
            r'<option value="([^"]*)"([^>]*)>(.*?)</option>', match.group(1), re.S):
        options.append((html.unescape(value), "selected" in attrs, label.strip()))
    return options


# ── pin 1: metadata choices render as <select> ────────────────────────────

@pytest.mark.asyncio
async def test_the_three_choice_settings_render_as_selects_with_their_metadata_options(
        config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    raw = page.text

    era = _select_options(raw, "f.Era")
    assert [(value, label) for value, _selected, label in era] == [
        ('"Modern"', "Modern"), ('"Coldwar"', "Coldwar"),
        ('"Gulfwar"', "Gulfwar"), ('"Vietnam"', "Vietnam")]
    assert [selected for _value, selected, _label in era] == [True, False, False, False]

    locale = _select_options(raw, "f.FootholdLocale")
    assert [(value, label) for value, _selected, label in locale] == [
        ('"EN"', "EN"), ('"DE"', "DE"), ('"FR"', "FR"), ('"ES"', "ES"),
        ('"RU"', "RU"), ('"PT-BR"', "PT-BR"), ('"TR"', "TR"), ('"IT"', "IT"),
        ('"zh-CN"', "zh-CN"), ('"zh-TW"', "zh-TW")]
    assert [selected for _value, selected, _label in locale] == [True] + [False] * 9

    cap = _select_options(raw, "f.CapDifficulty")
    assert [(value, label) for value, _selected, label in cap] == [
        ('"easy"', "easy"), ('"medium"', "medium"), ('"hard"', "hard")]
    assert [selected for _value, selected, _label in cap] == [False, True, False]


def test_posting_a_metadata_choice_value_round_trips():
    out = _save(FIXTURE, {"f.Era": '"Vietnam"', "f.CapDifficulty": '"hard"'})
    assert 'Era = "Vietnam"' in out
    assert 'CapDifficulty = "hard"' in out
    doc = configdoc.parse(out)
    assert doc.setting("Era").value == "Vietnam"
    assert doc.setting("CapDifficulty").value == "hard"


def test_posting_a_value_outside_the_choice_set_is_refused():
    out, errors = foothold_page._apply_form(
        configdoc.parse(FIXTURE), _Form({"f.Era": "Modern"}))
    assert errors, "an unquoted metadata literal must be refused"
    assert out == FIXTURE


# ── pin 1b: derived choices render and save ───────────────────────────────

@pytest.mark.asyncio
async def test_derived_choice_settings_render_as_selects(config_dir, monkeypatch,
                                                         stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    raw = page.text

    hide = _select_options(raw, "f.HideSAMOnMFD")
    assert [(value, label) for value, _selected, label in hide] == [
        ("false", "false"), ("true", "true"), ('"random"', "random")]
    assert [selected for _value, selected, _label in hide] == [False, False, True]

    red = _select_options(raw, "f.RedAiGroundSkill")
    assert [(value, label) for value, _selected, label in red] == [
        ('"Average"', "Average"), ('"Good"', "Good"), ('"High"', "High"),
        ('"Excellent"', "Excellent"), ('"Random"', "Random")]
    assert [selected for _value, selected, _label in red] == [False, False, False, True, False]

    cas = _select_options(raw, "f.CasDifficulty")
    assert [(value, label) for value, _selected, label in cas] == [
        ('"easy"', "easy"), ('"medium"', "medium"), ('"hard"', "hard")]
    assert [selected for _value, selected, _label in cas] == [False, True, False]


def test_saving_mixed_choice_literals_writes_the_exact_lua_literal():
    out_false = _save(FIXTURE, {"f.HideSAMOnMFD": "false"})
    assert 'HideSAMOnMFD = false' in out_false
    assert configdoc.parse(out_false).setting("HideSAMOnMFD").value is False

    out_random = _save(FIXTURE, {"f.HideSAMOnMFD": '"random"'})
    assert 'HideSAMOnMFD = "random"' in out_random
    assert configdoc.parse(out_random).setting("HideSAMOnMFD").value == "random"

    out_back = _save(out_false, {"f.HideSAMOnMFD": '"random"'})
    assert 'HideSAMOnMFD = "random"' in out_back

    out_true = _save(FIXTURE, {"f.HideSAMOnMFD": "true"})
    assert 'HideSAMOnMFD = true' in out_true

    out, errors = foothold_page._apply_form(
        configdoc.parse(FIXTURE), _Form({"f.HideSAMOnMFD": "random"}))
    assert errors, "an unquoted random token must be refused"
    assert out == FIXTURE


# ── pins 2 and 3: flattened MessageOfTheDay ───────────────────────────────

@pytest.mark.asyncio
async def test_message_of_the_day_renders_as_four_child_fields(
        config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    body = html.unescape(page.text)

    assert 'name="f.MessageOfTheDay.enabled"' in body
    assert 'name="f.MessageOfTheDay.durationSec"' in body
    assert 'name="f.MessageOfTheDay.intervalSec"' in body
    assert 'name="f.MessageOfTheDay.text"' in body
    assert re.search(r'<input type="number"[^>]*name="f\.MessageOfTheDay\.durationSec"', body)
    assert re.search(r'<input type="number"[^>]*name="f\.MessageOfTheDay\.intervalSec"', body)
    assert re.search(r'<input type="checkbox"[^>]*name="f\.MessageOfTheDay\.enabled"', body)
    assert re.search(r'<textarea[^>]*name="f\.MessageOfTheDay\.text"', body)
    assert 'name="rm.MessageOfTheDay"' not in body
    assert 'name="tv.MessageOfTheDay' not in body


def test_posting_the_four_message_of_the_day_children_writes_the_nested_table():
    out = _save(FIXTURE, {
        "f.MessageOfTheDay.enabled": "1",
        "f.MessageOfTheDay.durationSec": "30",
        "f.MessageOfTheDay.intervalSec": "900",
        "f.MessageOfTheDay.text": "Hello\nWorld",
    })
    assert "enabled = true" in out
    assert "durationSec = 30," in out
    assert "intervalSec = 900," in out
    doc = configdoc.parse(out)
    rows = {row.key: row.value for row in doc.setting("MessageOfTheDay").table.rows}
    assert rows == {"enabled": True, "durationSec": 30, "intervalSec": 900,
                    "text": "Hello\nWorld"}


# ── pin 4 (render): row visibility ────────────────────────────────────────

@pytest.mark.asyncio
async def test_pvp_false_hides_the_red_awacs_rows(config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    body = html.unescape(page.text)
    assert "Blue AWACS 1" in body
    assert "Blue AWACS 2" in body
    # Conditional rows are rendered for the live rule evaluator, marked hidden server-side.
    for label in ("Red AWACS 1", "Red AWACS 2"):
        row = re.search(r'<tr[^>]*data-live-row[^>]*>\s*<td title="%s"' % re.escape(label),
                        body, re.S)
        assert row, f"{label} row is missing"
        assert "hidden data-rule-hidden" in row.group(0)
        assert 'data-row-disabled="true"' in row.group(0)


@pytest.mark.asyncio
async def test_pvp_true_shows_all_four_awacs_rows(config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE_PVP)
    body = html.unescape(page.text)
    for label in ("Blue AWACS 1", "Blue AWACS 2", "Red AWACS 1", "Red AWACS 2"):
        assert label in body


# ── pin 4 (save): editable value-table cells and the hidden-row guard ─────

def test_tv_rewrites_the_number_and_keeps_the_row_comment():
    out = _save(FIXTURE, {"tv.AWACSRadioFrequencies.1": "260"})
    assert '["Blue AWACS 1"] = 260, -- Blue primary' in out
    assert '["Blue AWACS 1"] = 251' not in out
    assert configdoc.parse(out).setting("AWACSRadioFrequencies").table.rows[0].value == 260


def test_tv_change_to_a_hidden_row_is_ignored():
    out = _save(FIXTURE, {"tv.AWACSRadioFrequencies.3": "999"})
    assert out == FIXTURE
    assert '["Red AWACS 1"] = 253' in out


def test_tv_change_to_a_disabled_row_is_ignored():
    # With PvP=true, ConditionRows["DisabledAlt"] is disabled by PvEKillableAwacs|PvP:true.
    out = _save(FIXTURE_PVP, {"tv.ConditionRows.2": "77"})
    assert '["DisabledAlt"] = 2' in out
    assert out == FIXTURE_PVP


def test_checkbox_and_fieldtable_row_guards_ignore_hidden_and_disabled_rows():
    text = (
        '-- @gui label="Checks" editor="checkboxTable"\n'
        "Checks = {\n"
        '    -- @gui visibleWhen="PvP:false"\n'
        '    ["Hidden"] = false,\n'
        '    ["Shown"] = false,\n'
        "}\n"
        '-- @gui label="Fields" editor="fieldTable" fields="x:X:number"\n'
        "Fields = {\n"
        '    -- @gui disabledWhen="PvP:true"\n'
        '    ["Locked"] = { x = 1 },\n'
        "}\n"
        '-- @gui label="PvP"\n'
        "PvP = true\n"
    )
    doc = configdoc.parse(text)
    out, errors = foothold_page._apply_form(
        doc, _Form({"t.Checks.1": "1", "tf.Fields.1.x": "9"}))
    assert errors == []
    assert out == text


# ── pin 5: bucket / string-list ops ───────────────────────────────────────

def test_bucket_deactivate_comments_the_line_and_keeps_indent_and_comment():
    out = _save(FIXTURE, {
        "sl.ForbiddWeaponsInAllEra.deactivate": "weapons.bombs.RN-24"})
    assert '    -- "weapons.bombs.RN-24", -- Nukes for the Mig-21' in out
    assert out.count("\r\n") == FIXTURE.count("\r\n")
    assert "\n" not in out.replace("\r\n", "")


def test_bucket_activate_round_trips_byte_identically():
    deactivated = _save(FIXTURE, {
        "sl.ForbiddWeaponsInAllEra.deactivate": "weapons.bombs.RN-24"})
    activated = _save(deactivated, {
        "sl.ForbiddWeaponsInAllEra.activate": "weapons.bombs.RN-24"})
    assert activated == FIXTURE


def test_bucket_activate_brings_a_commented_candidate_back():
    out = _save(FIXTURE, {
        "sl.ForbiddWeaponsInAllEra.activate": "weapons.missiles.AIM_120"})
    assert '    "weapons.missiles.AIM_120",\r\n' in out
    assert '    -- "weapons.missiles.AIM_120"' not in out


def test_bucket_add_appends_a_quoted_line():
    out = _save(FIXTURE, {
        "sl.ForbiddWeaponsInAllEra.add": "weapons.bombs.NEW_ONE"})
    assert '    "weapons.bombs.NEW_ONE",\r\n}' in out
    assert out.count("\r\n") == FIXTURE.count("\r\n") + 1


def test_bucket_remove_drops_the_line():
    out = _save(FIXTURE, {
        "sl.ForbiddWeaponsInAllEra.remove": "weapons.bombs.OLD"})
    assert "weapons.bombs.OLD" not in out
    assert '    "weapons.bombs.RN-24", -- Nukes for the Mig-21' in out
    assert out.count("\r\n") == FIXTURE.count("\r\n") - 1


@pytest.mark.asyncio
async def test_bucket_renders_two_panes_and_a_catalog_search_field(
        config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    body = html.unescape(page.text)
    assert 'class="cfg-list" data-list-key="ForbiddWeaponsInAllEra"' in body
    assert 'data-weapon="Forbidden"' in body
    assert ('<section class="cfg-list-pane" data-list="commented" aria-label="Available weapons">'
            in body)
    assert '<section class="cfg-list-pane" data-list="active" aria-label="Forbidden">' in body
    # counts: two active items, one commented candidate in the fixture and one catalog suggestion
    assert re.search(r'aria-label="Forbidden">.*?data-list-n>2<', body, re.S)
    assert re.search(r'aria-label="Available weapons">.*?data-list-n>2<', body, re.S)
    suggested = re.search(
        r'<li class="cfg-list-row" data-value="weapons\.bombs\.GBU_38" data-suggested>.*?</li>',
        body, re.S)
    assert suggested, "a catalog suggestion is offered in the available pane"
    assert 'data-list-pick value="weapons.bombs.GBU_38"' in suggested.group(0)
    assert 'checked' not in suggested.group(0)
    # the custom-weapon controls: add is disabled until typed, custom id field is hidden
    assert 'data-custom-aircraft' in body and "+ Add custom weapon" in body
    assert re.search(r'data-remove-aircraft disabled>Remove entry', body)
    assert re.search(r'data-list-op="add" disabled>Add<', body)
    row = re.search(r'<li class="cfg-list-row" data-value="weapons\.bombs\.RN-24">.*?</li>',
                    body, re.S).group(0)
    assert 'data-list-pick value="weapons.bombs.RN-24"' in row
    assert 'checked' in row
    assert 'cfg-list-id' in row
    assert '<button' not in row
    # add box
    assert 'placeholder="DCS weapon ID"' in body
    assert 'data-list-add' in body
    # commented-out pane: an available-weapons section whose rows are unchecked pickboxes
    crow = re.search(r'<li class="cfg-list-row" data-value="weapons\.missiles\.AIM_120">.*?</li>',
                     body, re.S).group(0)
    assert 'data-list-pick value="weapons.missiles.AIM_120"' in crow
    assert 'checked' not in crow
    assert 'cfg-list-id' in crow
    assert 'data-list-filter' in body
    assert 'placeholder="Search by weapon, aircraft, or DCS ID"' in body
    assert 'data-weapon-type' in body and 'data-weapon-nav' in body
    assert "Available weapons" in body
    # the old hint for WarehouseWeaponCaps-style buckets is gone
    assert foothold_page.WAREHOUSE_HINT not in body


def test_bucket_field_rows_carry_the_contract_keys():
    sections, _total = foothold_page._build_sections(None, _doc(), catalog=CATALOG)
    field = next(f for section in sections for f in section["fields"]
                 if f.get("key") == "ForbiddWeaponsInAllEra")
    assert field["kind"] == "bucket"
    assert field["active_label"] == "Forbidden"
    assert field["commented_label"] == foothold_page.BUCKET_CANDIDATES
    assert field["counts"] == {"active": 2, "commented": 2}
    assert set(field["suggestions"]) == {
        "weapons.bombs.RN-24", "weapons.bombs.OLD",
        "weapons.missiles.AIM_120", "weapons.bombs.GBU_38"}
    for item in field["active"]:
        assert set(item) >= {"value", "line", "commented", "input_name"}
        assert item["commented"] is False
        assert item["input_name"] == "sl.ForbiddWeaponsInAllEra.deactivate"
    file_candidates = [item for item in field["candidates"] if not item.get("suggested")]
    suggested = [item for item in field["candidates"] if item.get("suggested")]
    assert {item["value"] for item in file_candidates} == {"weapons.missiles.AIM_120"}
    assert {item["value"] for item in suggested} == {"weapons.bombs.GBU_38"}
    for item in file_candidates:
        assert set(item) >= {"value", "line", "commented", "input_name"}
        assert item["commented"] is True
        assert item["input_name"] == "sl.ForbiddWeaponsInAllEra.activate"
    for item in suggested:
        assert set(item) >= {"value", "suggested"}
        assert item["suggested"] is True


_EMPTY_BUCKET = (
    '-- ============================================================================\n'
    '-- Aircraft / Weapons\n'
    '-- ============================================================================\n'
    '\n'
    '-- @gui label="Forbidden Weapons All Eras" editor="bucket" activeLabel="Forbidden"\n'
    'ForbiddWeaponsInAllEra = {\n'
    '    -- "weapons.missiles.AIM_120",\n'
    '}\n'
)


@pytest.mark.asyncio
async def test_bucket_empty_active_pane_shows_the_empty_sentence_and_keeps_add_usable(
        config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, _EMPTY_BUCKET)
    body = html.unescape(page.text)
    active = re.search(r'<section class="cfg-list-pane" data-list="active".*?</section>',
                       body, re.S).group(0)
    assert re.search(r'data-list-n>0<', active)
    assert '<li class="cfg-list-none" data-list-none>' in active
    assert "No weapons selected" in active
    available = re.search(r'<section class="cfg-list-pane" data-list="commented".*?</section>',
                          body, re.S).group(0)
    assert re.search(r'data-list-n>2<', available)
    assert available.count('class="cfg-list-row"') == 2
    add = re.search(r'<input[^>]*data-list-add[^>]*>', body).group(0)
    assert 'disabled' not in add
    assert 'data-list-op="add"' in body
    assert foothold_page.BUCKET_NONE_ACTIVE not in body


def test_bucket_suggestions_include_catalog_and_file_ids_and_free_text_add_works():
    sections, _total = foothold_page._build_sections(None, _doc(), catalog=CATALOG)
    field = next(f for section in sections for f in section["fields"]
                 if f.get("key") == "ForbiddWeaponsInAllEra")
    suggestions = field["suggestions"]
    for weapon in CATALOG:
        assert weapon in suggestions
    assert "weapons.bombs.RN-24" in suggestions
    assert "weapons.bombs.OLD" in suggestions
    assert "weapons.missiles.AIM_120" in suggestions
    # a value not in the catalog is still accepted and appended
    out = _save(FIXTURE, {"sl.ForbiddWeaponsInAllEra.add": "weapons.missiles.NOT_IN_CATALOG"})
    assert '    "weapons.missiles.NOT_IN_CATALOG",\r\n}' in out


# ── pin 6: CTLDPrices local linkedTable renders as fieldtable ─────────────

@pytest.mark.asyncio
async def test_ctld_prices_renders_available_price_and_rank_cells(
        config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    body = html.unescape(page.text)
    assert foothold_page.LINKED_HINT not in body.split("Available")[0]
    assert body.count(foothold_page.LINKED_HINT) == 1  # only the cross-table linked table
    assert "Available" in body and "Price" in body and "Rank" in body
    assert 'name="tf.CTLDPrices.1.available"' in body
    assert 'name="tf.CTLDPrices.1.price"' in body
    assert 'name="tf.CTLDPrices.1.reqRank"' in body
    assert re.search(r'name="tf\.CTLDPrices\.1\.price"[^>]*value="50"', body)
    assert re.search(r'name="tf\.CTLDPrices\.1\.reqRank"[^>]*value="1"', body)
    assert 'name="tv.CTLDPrices' not in body


@pytest.mark.asyncio
async def test_a_cross_table_linked_table_stays_a_hint(config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    body = html.unescape(page.text)
    assert 'name="tf.CrossLinked' not in body
    assert 'name="tv.CrossLinked' not in body
    assert foothold_page.LINKED_HINT in body
    # a linked table with local cells renders those and drops the cross-table column
    assert 'name="tf.CarrierRadios.1.tacan"' in body
    assert 'tf.CarrierRadios.1.ShopPrices' not in body


def test_ctld_prices_save_writes_the_inline_table_and_keeps_the_row_comment():
    out = _save(FIXTURE, {
        "tf.CTLDPrices.1.available": "1",
        "tf.CTLDPrices.1.price": "60",
        "tf.CTLDPrices.1.reqRank": "2",
    })
    assert ('["Engineer soldier"] = { available = true, price = 60, reqRank = 2 }, '
            '-- Blue Engineer soldier') in out


# ── pin 7: ShopPrices and ShopRankRequirements stay two editors ───────────

@pytest.mark.asyncio
async def test_shop_prices_and_shop_rank_requirements_are_two_editable_tables(
        config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    body = html.unescape(page.text)
    assert 'name="tv.ShopPrices.1" value="20"' in body
    assert 'name="tv.ShopRankRequirements.1" value="1"' in body
    assert 'name="tv.ShopRankRequirements.2" value="2"' in body
    assert 'name="rm.ShopPrices"' not in body
    assert 'name="rm.ShopRankRequirements"' not in body
    assert body.count('data-rm-selected disabled') >= 2


# ── pin 8: condition alternatives ─────────────────────────────────────────

def test_condition_alternatives_are_parsed_and_evaluated():
    doc = _doc()
    alt_row = doc.setting("ConditionRows").table.rows[0]
    alt = alt_row.gui.visible_when[0]
    assert alt.alternatives == ("PvP", "PvEKillableAwacs")
    assert alt.key == "PvP" and alt.values == ("true",)
    assert configrules.is_visible(alt_row.gui, {"PvP": "true", "PvEKillableAwacs": "false"})
    assert configrules.is_visible(alt_row.gui, {"PvP": "false", "PvEKillableAwacs": "true"})
    assert not configrules.is_visible(alt_row.gui, {"PvP": "false", "PvEKillableAwacs": "false"})

    disabled_row = doc.setting("ConditionRows").table.rows[1]
    disabled = disabled_row.gui.disabled_when[0]
    assert disabled.alternatives == ("PvEKillableAwacs", "PvP")
    assert configrules.matching_locks(disabled_row.gui,
                                      {"PvP": "true", "PvEKillableAwacs": "false"})
    assert not configrules.matching_locks(disabled_row.gui,
                                          {"PvP": "false", "PvEKillableAwacs": "false"})


@pytest.mark.asyncio
async def test_alternative_row_is_hidden_when_both_alternatives_are_false(
        config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    body = html.unescape(page.text)
    assert 'name="tv.ConditionRows.1"' in body
    assert 'name="tv.ConditionRows.2"' in body
    assert 'name="tv.ConditionRows.3"' in body
    alt_row = re.search(r'<tr[^>]*data-live-row[^>]*>\s*<td title="Alt"', body, re.S).group(0)
    assert "hidden data-rule-hidden" in alt_row
    assert 'data-row-disabled="true"' in alt_row
    disabled_row = re.search(r'<tr[^>]*data-live-row[^>]*>\s*<td title="DisabledAlt"', body, re.S).group(0)
    assert "data-rule-hidden" not in disabled_row
    assert 'data-row-disabled' not in disabled_row


@pytest.mark.asyncio
async def test_alternative_row_is_visible_and_disabled_alternative_marks_the_row(
        config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE_PVP)
    body = html.unescape(page.text)
    assert 'name="tv.ConditionRows.1"' in body
    assert re.search(r'name="tv\.ConditionRows\.2"[^>]*disabled', body)
    alt_row = re.search(r'<tr[^>]*data-live-row[^>]*>\s*<td title="Alt"', body, re.S).group(0)
    assert "data-rule-hidden" not in alt_row
    assert 'data-row-disabled' not in alt_row
    disabled_row = re.search(r'<tr[^>]*data-live-row[^>]*>\s*<td title="DisabledAlt"', body, re.S).group(0)
    assert 'data-row-disabled="true"' in disabled_row
    assert 'aria-disabled="true"' in disabled_row
    assert '"locked": [' in disabled_row and '["PvEKillableAwacs", "false"]' in disabled_row


# ── G4: dotted keys and sideMultiplier tuple ──────────────────────────────

@pytest.mark.asyncio
async def test_dotted_settings_and_side_multiplier_render(config_dir, monkeypatch, stub_catalog):
    page = await _render(config_dir, monkeypatch, FIXTURE)
    body = html.unescape(page.text)
    assert 'name="f.AIEN.config.blueAI"' in body
    assert re.search(r'name="f\.GlobalSettings\.difficultyScaling\.1"[^>]*value="1\.00"', body)
    assert re.search(r'name="f\.GlobalSettings\.difficultyScaling\.2"[^>]*value="1\.00"', body)
    assert 'min="0.1"' in body and 'max="5.0"' in body and 'step="0.05"' in body
    assert "RED" in body and "BLUE" in body


def test_side_multiplier_and_dotted_scalar_post_round_trip():
    out = _save(FIXTURE, {
        "f.GlobalSettings.difficultyScaling.1": "1.5",
        "f.GlobalSettings.difficultyScaling.2": "2.0",
        "f.AIEN.config.blueAI": "0",
    })
    assert "GlobalSettings.difficultyScaling = { [1]=1.5, [2]=2.0 }" in out
    assert "AIEN.config.blueAI = false" in out


# ── review fixes: visibility guard, type coercion, gui bounds, duplicate rows ──

def test_posting_a_visible_when_hidden_setting_is_ignored_while_a_visible_sibling_applies():
    text = (
        '-- @gui label="PvP"\n'
        "PvP = false\n"
        '-- @gui label="Hidden" visibleWhen="PvP:true"\n'
        "HiddenSetting = 1\n"
        '-- @gui label="Visible"\n'
        "VisibleSetting = 2\n"
    )
    out, errors = foothold_page._apply_form(
        configdoc.parse(text),
        _Form({"f.HiddenSetting": "7", "f.VisibleSetting": "3"}))
    assert errors == []
    assert "HiddenSetting = 1" in out
    assert "VisibleSetting = 3" in out


_RECORD_WITH_VISIBLE_CHILD = (
    '-- @gui label="PvP"\n'
    "PvP = false\n"
    '-- @gui label="Record"\n'
    "Record = {\n"
    "    enabled = true,\n"
    '    -- @gui controlType="multiline"\n'
    '    text = "hello",\n'
    '    -- @gui visibleWhen="PvP:true"\n'
    "    secret = 5,\n"
    "}\n"
)


def test_posting_a_hidden_flattened_child_is_ignored_while_a_visible_child_applies():
    doc = configdoc.parse(_RECORD_WITH_VISIBLE_CHILD)
    assert doc.setting("Record").flatten_as_entries
    out, errors = foothold_page._apply_form(
        doc, _Form({"f.Record.enabled": "0", "f.Record.secret": "9"}))
    assert errors == []
    assert "enabled = false" in out
    assert "secret = 5" in out
    assert "secret = 9" not in out


def test_flipping_the_condition_in_the_same_post_shows_the_guarded_child():
    # Fields apply in document order: PvP sits before Record, so flipping it in the same
    # POST makes the secret child visible before its own field is reached.
    out, errors = foothold_page._apply_form(
        configdoc.parse(_RECORD_WITH_VISIBLE_CHILD),
        _Form({"f.PvP": "1", "f.Record.secret": "9"}))
    assert errors == []
    assert "PvP = true" in out
    assert "secret = 9" in out


def test_a_string_setting_posted_true_stays_the_quoted_literal_text():
    text = 'SomeString = "hello"\nOtherString = "x"\nSomeFlag = false\nSomeCount = 1\n'
    out, errors = foothold_page._apply_form(
        configdoc.parse(text),
        _Form({"f.SomeString": "true", "f.OtherString": "false",
               "f.SomeFlag": "true", "f.SomeCount": "42"}))
    assert errors == []
    assert 'SomeString = "true"' in out
    assert 'OtherString = "false"' in out
    assert "SomeFlag = true" in out
    assert "SomeCount = 42" in out
    parsed = configdoc.parse(out)
    assert parsed.setting("SomeString").value == "true"
    assert parsed.setting("OtherString").value == "false"
    assert parsed.setting("SomeFlag").value is True
    assert parsed.setting("SomeCount").value == 42


def test_a_number_post_outside_gui_min_max_is_refused_and_the_boundary_is_accepted():
    text = '-- @gui label="Bounded" min="1" max="60"\nBounded = 5\n'
    out, errors = foothold_page._apply_form(
        configdoc.parse(text), _Form({"f.Bounded": "99999"}))
    assert errors and errors[0] == "Bounded: 99999 is above the maximum 60"
    assert out == text
    out, errors = foothold_page._apply_form(
        configdoc.parse(text), _Form({"f.Bounded": "0"}))
    assert errors and errors[0] == "Bounded: 0 is below the minimum 1"
    assert out == text
    for boundary in ("1", "60"):
        out, errors = foothold_page._apply_form(
            configdoc.parse(text), _Form({"f.Bounded": boundary}))
        assert errors == []
        assert f"Bounded = {boundary}" in out


def test_a_table_row_cell_outside_its_gui_bounds_is_refused():
    text = (
        '-- @gui label="Radios"\n'
        "Radios = {\n"
        '    -- @gui min="10" max="60"\n'
        "    [1] = 20,\n"
        "}\n"
    )
    out, errors = foothold_page._apply_form(
        configdoc.parse(text), _Form({"tv.Radios.1": "999"}))
    assert errors and errors[0] == "Radios: 999 is above the maximum 60"
    assert out == text
    out, errors = foothold_page._apply_form(
        configdoc.parse(text), _Form({"tv.Radios.1": "60"}))
    assert errors == []
    assert "[1] = 60" in out


def test_a_side_multiplier_value_outside_gui_bounds_is_refused():
    out, errors = foothold_page._apply_form(
        configdoc.parse(FIXTURE),
        _Form({"f.GlobalSettings.difficultyScaling.1": "9"}))
    assert errors and errors[0].startswith("GlobalSettings.difficultyScaling:")
    assert "above the maximum 5.00" in errors[0]
    assert out == FIXTURE
    out, errors = foothold_page._apply_form(
        configdoc.parse(FIXTURE),
        _Form({"f.GlobalSettings.difficultyScaling.1": "5"}))
    assert errors == []
    assert "difficultyScaling = { [1]=5, [2]=1.0 }" in out


def test_posting_a_duplicate_row_key_is_refused_with_the_key_in_the_error():
    out, errors = foothold_page._apply_form(
        configdoc.parse(FIXTURE),
        _Form({"add.ShopPrices.key": "smoke", "add.ShopPrices.value": "30"}))
    assert errors and errors[0] == "ShopPrices: 'ShopPrices' already has a row keyed 'smoke'"
    assert out == FIXTURE


# ── pin 9: weaponcatalog parse units (no network) ─────────────────────────

def _catalog_body(ids, *, schema=1, tag="v6.7.2"):
    import json
    return json.dumps({"schema": schema, "releaseTag": tag, "weaponIds": list(ids)})


def test_weapon_catalog_parse_accepts_a_valid_catalog():
    body = _catalog_body(["weapons.missiles.AIM_120", "weapons.bombs.GBU_38"])
    assert weaponcatalog.parse(body, "v6.7.2") == (
        "weapons.missiles.AIM_120", "weapons.bombs.GBU_38")
    assert weaponcatalog.parse(body.encode("utf-8"), "v6.7.2") == (
        "weapons.missiles.AIM_120", "weapons.bombs.GBU_38")


def test_weapon_catalog_parse_drops_duplicates():
    body = _catalog_body(["weapons.missiles.AIM_120", "weapons.missiles.AIM_120"])
    assert weaponcatalog.parse(body, "v6.7.2") == ("weapons.missiles.AIM_120",)


def test_weapon_catalog_parse_rejects_bad_schema_tag_and_ids():
    assert weaponcatalog.parse(_catalog_body(["weapons.missiles.AIM_120"], schema=2),
                               "v6.7.2") == ()
    assert weaponcatalog.parse(_catalog_body(["weapons.missiles.AIM_120"], tag="v6.7.1"),
                               "v6.7.2") == ()
    assert weaponcatalog.parse(_catalog_body(["missiles.AIM_120"]), "v6.7.2") == ()
    assert weaponcatalog.parse(_catalog_body(["weapons.Missiles.AIM_120"]), "v6.7.2") == ()
    assert weaponcatalog.parse(_catalog_body(["weapons.a"]), "v6.7.2") == ()


def test_weapon_catalog_parse_rejects_empty_and_oversized_bodies():
    assert weaponcatalog.parse("", "v6.7.2") == ()
    assert weaponcatalog.parse(b"", "v6.7.2") == ()
    assert weaponcatalog.parse(_catalog_body([]), "v6.7.2") == ()
    many = [f"weapons.bombs.W{i:04d}" for i in range(5001)]
    assert weaponcatalog.parse(_catalog_body(many), "v6.7.2") == ()
    too_long = "weapons.bombs." + "A" * 300
    assert weaponcatalog.parse(_catalog_body([too_long]), "v6.7.2") == ()


def _release_url(tag="v6.7.2"):
    return f"https://api.github.com/repos/{releases.REPO}/releases/tags/{tag}"


def _catalog_url(tag="v6.7.2"):
    return f"{releases.RELEASE_URL}/download/{tag}/{weaponcatalog.CATALOG_NAME}"


def _release_body(tag="v6.7.2", *, size=None, digest=None):
    import hashlib
    import json
    payload = _catalog_body(["weapons.missiles.AIM_120"]).encode("utf-8")
    size = len(payload) if size is None else size
    digest = hashlib.sha256(payload).hexdigest() if digest is None else digest
    asset = {
        "name": weaponcatalog.CATALOG_NAME,
        "browser_download_url": _catalog_url(tag),
        "state": "uploaded",
        "size": size,
        "digest": f"sha256:{digest}",
    }
    return json.dumps({
        "tag_name": tag, "draft": False, "prerelease": False, "assets": [asset],
    }).encode("utf-8")


@pytest.mark.asyncio
async def test_weapon_catalog_search_follows_verified_latest_asset(monkeypatch):
    import hashlib
    import json

    weaponcatalog.clear_cache()
    bomb = "weapons.bombs.GBU_38"
    rack = "weapons.adapters.LAU"
    extra = "weapons.missiles.EXTRA"
    data = dict(schema=1, releaseTag="v6.7.2", weaponIds=[bomb],
                metadata={bomb: dict(label="Test bomb", aliases=["GPS"], aircraft=["F-16C_50"]),
                          rack: dict(aircraft=["A-10C", "F-16C_50"])},
                mounts={rack: {"bombs": ["F-16C_50"]}}, supplemental={extra: {}})

    async def latest():
        return releases.parse_release(_release_body(size=len(body), digest=hashlib.sha256(body).hexdigest()))

    async def fetch(url, limit):
        assert url == _catalog_url() and limit == len(body)
        return body

    monkeypatch.setattr(releases, "latest", latest)
    monkeypatch.setattr(releases, "_fetch", fetch)
    try:
        body = json.dumps(data).encode()
        assert weaponcatalog.parse(body, "v6.7.2") == (bomb,)
        assert await weaponcatalog.load_latest() == (bomb, rack, extra)
        search = weaponcatalog.search_metadata()
        assert search[bomb] == (["Test bomb", "GPS"], ["F-16C_50"])
        assert search[rack][2] == {"bombs": ["F-16C_50"]}
        for invalid in (dict(mounts={rack: {"bombs": ["Ka-50"]}}), dict(supplemental={bomb: {}}),
                        dict(metadata={bomb: dict(aliases=[None])}), dict(supplemental={"unknown": {}})):
            body = json.dumps(data | invalid).encode()
            assert await weaponcatalog.load_latest() == (bomb, rack, extra)
            assert weaponcatalog.search_metadata() is search
        legacy_mods = weaponcatalog.mod_weapon_ids()
        for mods, expected in (({"missiles": ["EXTRA"]}, (extra,)), ({"bombs": ["GBU_38"]}, (bomb,)), ({}, ())):
            body = json.dumps(data | {"modWeapons": mods}).encode()
            assert await weaponcatalog.load_latest() == (bomb, rack, extra)
            assert set(weaponcatalog.mod_weapon_ids()) == set(legacy_mods).union(expected)
        for mods in ({"missiles": ["unknown"]}, {"bombs": ["GBU_38", "GBU_38"]}, {"bombs": "GBU_38"}, []):
            body = json.dumps(data | {"modWeapons": mods, "metadata": {rack: data["metadata"][rack]}}).encode()
            assert await weaponcatalog.load_latest() == (bomb, rack, extra)
            assert weaponcatalog.search_metadata()[bomb] == search[bomb]
            assert set(weaponcatalog.mod_weapon_ids()) == set(legacy_mods)
        # A store moved back into ordinary stock must lose its offline badge.
        moved = "weapons.missiles.AIM_9X2"
        body = json.dumps(data | {"weaponIds": [moved, bomb], "modWeapons": {}}).encode()
        assert await weaponcatalog.load_latest() == (moved, bomb, rack, extra)
        assert set(weaponcatalog.mod_weapon_ids()) == set(legacy_mods) - {moved}
        body = _catalog_body([bomb]).encode()
        assert await weaponcatalog.load_latest() == (bomb,)
        assert weaponcatalog.mod_weapon_ids() == legacy_mods
        assert weaponcatalog.search_metadata()[bomb] != search[bomb]
    finally:
        weaponcatalog.clear_cache()


@pytest.mark.asyncio
async def test_weapon_catalog_load_caches_success_and_returns_empty_on_failure(monkeypatch):
    weaponcatalog.clear_cache()
    calls: list[tuple[str, int]] = []
    payload = _catalog_body(["weapons.missiles.AIM_120"]).encode("utf-8")

    async def fake_fetch(url, limit):
        calls.append((url, limit))
        if url == _release_url():
            return _release_body()
        assert url == _catalog_url()
        return payload

    monkeypatch.setattr(releases, "_fetch", fake_fetch)
    first = await weaponcatalog.load("v6.7.2")
    second = await weaponcatalog.load("v6.7.2")
    assert first == second == ("weapons.missiles.AIM_120",)
    assert calls == [(_release_url(), 1024 * 1024), (_catalog_url(), len(payload))]

    async def failing_fetch(url, limit):
        raise RuntimeError("offline")

    monkeypatch.setattr(releases, "_fetch", failing_fetch)
    assert await weaponcatalog.load("v6.7.3") == ()
    assert await weaponcatalog.load("") == ()
    weaponcatalog.clear_cache()


@pytest.mark.asyncio
async def test_weapon_catalog_rejects_shape_injection_tags_without_any_fetch(monkeypatch):
    weaponcatalog.clear_cache()
    calls: list[str] = []

    async def fake_fetch(url, limit):
        calls.append(url)
        return _release_body()

    monkeypatch.setattr(releases, "_fetch", fake_fetch)
    for tag in ("v6.7.2/../../x", "v1?x=", "a#frag", "v6.7.2" + "0" * 300,
                "v6.7.2-beta", "v6.7.2\nx", "..", "6.7.2.3.4", "v6"):
        assert await weaponcatalog.load(tag) == (), tag
    assert calls == []
    assert weaponcatalog.valid_tag("v6.7.2") == "v6.7.2"
    assert weaponcatalog.valid_tag("6.7") == "6.7"
    assert weaponcatalog.valid_tag("V6.7.2") is None
    assert weaponcatalog.valid_tag("") is None
    weaponcatalog.clear_cache()


@pytest.mark.asyncio
async def test_weapon_catalog_negative_cache_does_not_refetch_a_failed_tag(monkeypatch):
    weaponcatalog.clear_cache()
    calls: list[str] = []

    async def failing_fetch(url, limit):
        calls.append(url)
        raise RuntimeError("offline")

    monkeypatch.setattr(releases, "_fetch", failing_fetch)
    assert await weaponcatalog.load("v6.7.2") == ()
    assert await weaponcatalog.load("v6.7.2") == ()
    assert len(calls) == 1, "a failed tag must stay negatively cached for the TTL"
    weaponcatalog.clear_cache()


class _FakeContent:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def iter_any(self):
        for chunk in self.chunks:
            yield chunk


class _FakeResponse:
    def __init__(self, chunks, status=200):
        self.status = status
        self.headers = {}
        self.request_info = None
        self.history = ()
        self.content = _FakeContent(chunks)
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.closed = True
        return False


class _FakeSession:
    def __init__(self, responses, calls, timeouts):
        self._responses = responses
        self._calls = calls
        self._timeouts = timeouts

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, allow_redirects=True):
        self._calls.append((url, allow_redirects))
        return self._responses.pop(0)


def _install_session(monkeypatch, responses):
    calls: list[tuple[str, bool]] = []
    timeouts: list[float] = []

    def fake_session(timeout):
        timeouts.append(timeout)
        return _FakeSession(responses, calls, timeouts)

    monkeypatch.setattr(releases, "_session", fake_session)
    return calls, timeouts


@pytest.mark.asyncio
async def test_weapon_catalog_stream_aborts_past_the_body_cap_and_returns_empty(monkeypatch):
    weaponcatalog.clear_cache()
    oversize_chunk = b"x" * (weaponcatalog.MAX_BODY_BYTES // 2 + 1)
    metadata = _FakeResponse([_release_body(size=weaponcatalog.MAX_BODY_BYTES, digest="0" * 64)])
    response = _FakeResponse([oversize_chunk, oversize_chunk])
    calls, timeouts = _install_session(monkeypatch, [metadata, response])
    assert await weaponcatalog.load("v6.7.2") == ()
    assert response.closed, "the stream must be closed when the body cap is exceeded"
    assert calls == [(_release_url(), False), (_catalog_url(), False)]
    assert timeouts == [15.0, 15.0]

    # A catalog asset that declares more than the cap is refused before its body is fetched.
    weaponcatalog.clear_cache()
    declared = _FakeResponse([_release_body(size=weaponcatalog.MAX_BODY_BYTES + 1)])
    calls, _ = _install_session(monkeypatch, [declared])
    assert await weaponcatalog.load("v6.7.2") == ()
    assert calls == [(_release_url(), False)]
    weaponcatalog.clear_cache()


@pytest.mark.asyncio
async def test_weapon_catalog_stream_reads_a_small_body_through_the_stream(monkeypatch):
    weaponcatalog.clear_cache()
    payload = _catalog_body(["weapons.missiles.AIM_120"]).encode("utf-8")
    metadata = _FakeResponse([_release_body()])
    response = _FakeResponse([payload[:10], payload[10:], b""])
    calls, timeouts = _install_session(monkeypatch, [metadata, response])
    assert await weaponcatalog.load("v6.7.2") == ("weapons.missiles.AIM_120",)
    assert metadata.closed and response.closed
    assert calls == [(_release_url(), False), (_catalog_url(), False)]
    assert timeouts == [15.0, 15.0]
    weaponcatalog.clear_cache()


@pytest.mark.asyncio
async def test_weapon_catalog_non_200_returns_empty_and_closes_the_response(monkeypatch):
    weaponcatalog.clear_cache()
    metadata = _FakeResponse([_release_body()])
    response = _FakeResponse([b"{}"], status=404)
    _install_session(monkeypatch, [metadata, response])
    assert await weaponcatalog.load("v6.7.2") == ()
    assert metadata.closed and response.closed
    weaponcatalog.clear_cache()


def test_foothold_plugin_imports_with_httpx_blocked():
    repo = Path(__file__).resolve().parents[1]
    probe = (
        "import sys\n"
        "sys.modules['httpx'] = None\n"
        "import plugins.foothold.webui\n"
        "import plugins.foothold.weaponcatalog\n"
        "import plugins.foothold.releases\n"
        "print('foothold imports without httpx')\n"
    )
    done = subprocess.run([sys.executable, "-c", probe], cwd=repo,
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    assert "foothold imports without httpx" in done.stdout


# ── pin 10: the shipped script parses ─────────────────────────────────────

@requires_node
def test_the_foothold_script_passes_node_syntax_check():
    path = Path(foothold_page.__file__).parent / "static" / "foothold.js"
    done = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr


# ── pin 11: shipped On/Off CSS and dirty tracking in a real browser ───────

def _shipped_css() -> str:
    root = Path(foothold_page.__file__).resolve().parents[2]
    return (root / "services" / "webservice" / "static" / "shell.css").read_text(encoding="utf-8")


class _BrowserPage:
    """Context manager returning one Chromium page loaded with *html*."""

    def __init__(self, html: str):
        self.html = html
        self._play = None
        self._browser = None
        self.page = None

    def __enter__(self):
        ensure_playwright_browser()
        from playwright.sync_api import sync_playwright
        self._play = sync_playwright().start()
        self._browser = self._play.chromium.launch()
        self.page = self._browser.new_page()
        self.page.set_content(self.html)
        return self.page

    def __exit__(self, *exc):
        if self._browser is not None:
            self._browser.close()
        if self._play is not None:
            self._play.stop()
        return False


@pytest.mark.parametrize(("term", "ids"), [
    ("tald", {"ADM_141A", "ADM_141B"}),
    ("talds", {"ADM_141A", "ADM_141B"}),
    ("harm", {"AGM_88", "POBIT_F16V_AGM88E", "POBIT_F16V_AGM88F", "POBIT_F16V_SIAW"}),
    ("fox 3", {"AIM_120", "AIM_120C", "AIM_54", "AIM_54A_Mk47", "AIM_54A_Mk60", "AIM_54C_Mk47",
               "AIM_54C_Mk60", "MICA_R", "P_77", "PL-12", "SD-10"}),
    ("maverick", {"AGM_65" + model for model in "ABDEFGHKL"}),
    ("phoenix", {"AIM_54", "AIM_54A_Mk47", "AIM_54A_Mk60", "AIM_54C_Mk47", "AIM_54C_Mk60"}),
])
def test_weapon_names_are_search_metadata_only(term, ids):
    found = {key for key, (terms, _) in weaponcatalog.search_metadata().items()
             if any(term in name.casefold() for name in terms)}
    assert found == {"weapons.missiles." + weapon for weapon in ids}


def test_weapon_search_includes_checked_and_available_new_rows(config_dir, monkeypatch):
    import asyncio

    active = "weapons.missiles.POBIT_F16V_AGM88E"
    inactive = "weapons.missiles.POBIT_F16V_AGM88F"
    sample = FIXTURE.replace("weapons.bombs.OLD", active).replace("weapons.missiles.AIM_120", inactive)

    async def additions(server, target):
        return {"ForbiddWeaponsInAllEra": [active, inactive]}

    monkeypatch.setattr(foothold_page.missions, "config_additions", additions)
    catalog = (active, inactive, "weapons.missiles.POBIT_F16V_SIAW", "weapons.missiles.AGM_88",
               "weapons.missiles.P_77", "weapons.missiles.AIM_120C", "weapons.missiles.POBIT_F16V_AIM120D")
    response = asyncio.run(_render(config_dir, monkeypatch, sample, catalog=catalog))
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b.*?</script>", "", response.text, flags=re.S)
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.set_default_timeout(3000)
        page.locator('[data-first-addition]').click()
        bucket = page.locator('[data-weapon="Forbidden"]')
        search = bucket.locator('[data-list-filter]')
        search.fill("HARM")
        assert bucket.locator(f'li[data-value="{active}"]').is_hidden()
        assert bucket.locator('[data-list="commented"] li[data-value]:visible').get_attribute("data-value") == catalog[3]
        bucket.locator('[data-weapon-mods]').check()
        for term in ("HARM", "ARM", "AGM_88", "anti-radar"):
            search.fill(term)
            assert bucket.locator('[data-weapon-hit]').get_attribute("data-value") == active
            assert bucket.locator('[data-list="commented"] li[data-value]:visible').count() == 3
        for weapon, variant in ((active, "E"), (inactive, "F")):
            row = bucket.locator(f'li[data-value="{weapon}"]')
            assert row.locator('.fh-new').is_visible()
            assert row.locator('[data-mod-badge]').is_visible()
            assert row.locator('.cfg-list-id').inner_text() == f"POBIT F16V AGM88{variant} HARM"
            assert row.locator('input').is_checked() == (weapon == active)
        for term in ("fox 3", "Fox3", "Fox-3", "Fox Three"):
            search.fill(term)
            matches = bucket.locator('[data-list="commented"] li[data-value]:visible')
            assert set(matches.evaluate_all("rows => rows.map(row => row.dataset.value)")) == set(catalog[4:6])
        assert bucket.locator('[data-bucket-op]').count() == 0


def test_equipment_matches_both_sides_without_jumping_on_edits(config_dir, monkeypatch):
    import asyncio

    sample = FIXTURE + '''
-- @gui label="Allowed aircraft" editor="bucket" activeLabel="Allowed aircraft"
allowedPlanesBlue = {
    "F-104G",
    "F-16C_50",
    -- "A-4E-C",
}
'''
    sample = sample.replace('"weapons.bombs.OLD",', "\n".join(f'"weapons.bombs.TEST_{i:02}",' for i in range(60)))
    bomb, missile, rack = "weapons.bombs.GBU_38", "weapons.missiles.AGM_65D", "weapons.adapters.TEST"
    monkeypatch.setattr(weaponcatalog, "search_metadata", lambda: {
        bomb: (["GBU-38", "JDAM"], ["F-16C_50"]),
        missile: (["AGM-65D Maverick"], ["F-16C_50", "A-10C"]),
        rack: (["Test rack"], ["F-16C_50", "A-10C"], {"bombs": ["F-16C_50"], "nurs": ["A-10C"]}),
    })
    response = asyncio.run(_render(config_dir, monkeypatch, sample, catalog=(bomb, missile, rack)))
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b.*?</script>", "", response.text, flags=re.S)
    with _BrowserPage("<style>" + _shipped_css() + "</style>" + markup + "<script>" + script + "</script>") as page:
        page.set_default_timeout(3000)
        page.locator('[data-nav-section="sec-aircraft-weapons"]').click()
        page.locator('[data-equipment-tab="Aircraft"]').click()
        aircraft = page.locator('[data-list-key="allowedPlanesBlue"]')
        search = aircraft.locator('[data-list-filter]')
        search.fill("F-104")
        assert aircraft.locator('[data-weapon-current]').get_attribute("data-value") == "F-104G"
        search.fill("F-1")
        assert aircraft.locator('[data-weapon-hit]').count() == 2
        search.press("Enter")
        assert aircraft.locator('[data-weapon-current]').get_attribute("data-value") == "F-16C_50"
        search.fill("Skyhawk")
        assert aircraft.locator('[data-list="commented"] li[data-value]:visible').get_attribute("data-value") == "A-4E-C"
        page.locator('[data-equipment-tab="Restrictions"]').click()
        bucket = page.locator('[data-weapon="Forbidden"]')
        search = bucket.locator('[data-list-filter]')
        available = bucket.locator('[data-list="commented"]')
        active = bucket.locator('[data-list="active"]')
        for term, expected in (("Viper bombs", {bomb, rack}), ("bombs F-16", {bomb, rack}),
                               ("A-10 rockets", {rack}), ("A-10 bombs", set()),
                               ("F-16 Maverick", {missile}), ("Maverick F-16", {missile})):
            search.fill(term)
            rows = available.locator('li[data-value]:visible')
            assert set(rows.evaluate_all("rows => rows.map(r => r.dataset.value)")) == expected
        assert page.locator('[data-bucket-op]').count() == 0
        search.fill("TEST")
        assert "rgb(69, 213, 223)" in active.locator('[data-weapon-current] .cfg-list-pick').evaluate(
            "el => getComputedStyle(el).boxShadow")
        for selector, color in (('[data-weapon-current]', "rgb(10, 75, 80)"),
                                ('[data-weapon-hit]:not([data-weapon-current])', "rgb(10, 75, 80)")):
            row = active.locator(selector + ' .cfg-list-pick').first
            assert row.evaluate("el => getComputedStyle(el).backgroundColor") == color
        pane = active.locator('[data-list-rows]')
        pane.evaluate("el => el.scrollTop = el.scrollHeight / 2")
        top = pane.evaluate("el => el.scrollTop")
        assert top > 0
        value = "weapons.bombs.TEST_33"
        active.locator(f'li[data-value="{value}"] input').click()
        assert pane.evaluate("el => el.scrollTop") == top
        assert available.locator('[data-aircraft-change="removed"]').is_visible()
        assert page.locator('[data-bucket-op]').input_value() == value
        available.locator(f'li[data-value="{value}"] input').click()
        assert pane.evaluate("el => el.scrollTop") == top
        assert page.locator('[data-bucket-op]').count() == 0
        available.locator(f'li[data-value="{rack}"] input').click()
        assert active.locator('[data-aircraft-change="added"]').is_visible()
        assert page.locator('[data-bucket-op]').input_value() == rack


def test_mod_filter_distinguishes_stock_and_mod_ids_in_both_catalog_sections():
    mods = set(weaponcatalog.mod_weapon_ids())
    # A stock rack and a mod container can even share the same name.
    assert mods.isdisjoint({"weapons.missiles.AIM_9X", "weapons.adapters.BRU_42A", "weapons.adapters.BRU_57"})
    assert {"weapons.missiles.AIM_9X2", "weapons.missiles.AIM_9X3", "weapons.containers.BRU_42A",
            "weapons.missiles.POBIT_F16V_AGM154C", "weapons.bombs.POBIT_F16V_AGM154C",
            "weapons.adapters.F16V_gbu_sdb_BRU61"} <= mods


def test_mod_filter_is_shared_and_never_changes_membership(config_dir, monkeypatch):
    import asyncio

    stock, mod = "weapons.missiles.AIM_9X", "weapons.missiles.AIM_9X2"
    other = "weapons.missiles.AIM_9X3"
    sample = FIXTURE.replace('Era = "Modern"', 'Era = "Modern"\r\nAllowMods = false')
    sample = sample.replace("weapons.bombs.OLD", mod) + '''
-- @gui editor="bucket"
WarehouseWeaponCaps = { "weapons.missiles.AIM_9X" }
-- @gui editor="bucket"
restrictedWeapons = { "weapons.missiles.AIM_9X" }
-- @gui editor="bucket"
restrictedWeaponsVietnam = { "weapons.missiles.AIM_9X" }
WarehouseWeaponsAllowedAtAirbases = { ["Test"] = { ["weapons.missiles.AIM_9X2"] = { "One" } } }
WarehouseWeaponLocationAirbases = { ["Test"] = { "One", "Two" } }
'''
    response = asyncio.run(_render(config_dir, monkeypatch, sample, catalog=(stock, mod, other)))
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b.*?</script>", "", response.text, flags=re.S)
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.set_default_timeout(3000)
        toggles = page.locator('[data-weapon-mods]')
        assert toggles.count() == 5
        assert page.locator('[data-weapon-mods]:checked').count() == 0
        page.locator('[data-nav-section="sec-aircraft-weapons"]').click()
        page.locator('[data-equipment-tab="Restrictions"]').click()
        page.locator('[data-restriction="all"]').click()
        bucket = page.locator('[data-weapon="Forbidden"]')
        search = bucket.locator('[data-list-filter]')
        search.fill("AIM 9")
        active = bucket.locator(f'li[data-value="{mod}"]')
        assert active.is_hidden() and active.locator('input').is_checked()
        assert bucket.locator('li[data-value]:visible').get_attribute('data-value') == stock
        bucket.locator('[data-custom-aircraft]').click()
        bucket.locator('[data-list-add]').fill("AIM 9")
        suggestions = bucket.locator('[data-weapon-suggestions] button')
        assert suggestions.count() == 1 and suggestions.first.get_attribute("value") == stock
        bucket.locator('[data-weapon-mods]').check()
        assert page.locator('[data-weapon-mods]:checked').count() == 5
        assert suggestions.count() == 3
        assert active.locator('[data-mod-badge]').is_visible()
        assert bucket.locator(f'li[data-value="{other}"] [data-mod-badge]').is_visible()
        assert bucket.locator(f'li[data-value="{stock}"] [data-mod-badge]').count() == 0
        assert bucket.locator('[data-list="active"] li[data-value]:visible').count() == 1
        assert page.locator('.cfg-save').is_disabled()
        active.locator('input').uncheck()
        page.locator('[data-equipment-tab="Locations"]').click()
        picker = page.locator('[data-locations]')
        picker.locator('[data-location-weapon]').fill("AIM 9")
        assert picker.locator('[data-weapon-suggestions] button').count() == 3
        picker.locator('[data-weapon-mods]').uncheck()
        assert picker.locator('[data-weapon-suggestions] button').count() == 1
        assert picker.locator('[data-location-edit]').is_visible()
        assert page.locator('[data-bucket-op]').input_value() == mod
        page.locator('[data-equipment-tab="Restrictions"]').click()
        bucket.locator('[data-weapon-mods]').check()
        assert active.locator('[data-aircraft-change="removed"]').is_visible()
        active.locator('input').check()
        assert page.locator('[data-bucket-op]').count() == 0
        assert page.locator('.cfg-save').is_disabled()


@pytest.mark.parametrize("show_mods", [False, True])
def test_custom_weapon_id_wins_over_a_longer_suggestion(config_dir, monkeypatch, show_mods):
    import asyncio

    custom = "weapons.missiles.SP_AIM_120D"
    known = custom + "3"
    sample = FIXTURE.replace('Era = "Modern"', 'Era = "Vietnam"') + '''
-- @gui editor="bucket"
restrictedWeaponsVietnam = {
    "weapons.bombs.RN-24",
}
WarehouseWeaponsAllowedAtAirbases = { ["Test"] = {} }
WarehouseWeaponLocationAirbases = { ["Test"] = { "One", "Two" } }
'''
    response = asyncio.run(_render(config_dir, monkeypatch, sample, catalog=(known,)))
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b.*?</script>", "", response.text, flags=re.S)
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.set_default_timeout(3000)
        page.locator('[data-nav-section="sec-aircraft-weapons"]').click()
        page.locator('[data-equipment-tab="Restrictions"]').click()
        bucket = page.locator('[data-list-key="restrictedWeaponsVietnam"]')
        bucket.locator('[data-weapon-mods]').set_checked(show_mods)
        bucket.locator('[data-list-filter]').fill(known)
        bucket.locator('[data-custom-aircraft]').click()
        field = bucket.locator('[data-list-add]')
        add = bucket.locator('[data-list-op="add"]')
        field.fill(known)
        assert add.is_disabled()
        field.fill(custom)
        assert bucket.locator('[data-weapon-suggestions] button').count() == int(show_mods)
        assert add.is_enabled()
        if show_mods:
            field.press("Enter")
        else:
            add.click()
        assert bucket.locator(f'[data-list="active"] li[data-value="{custom}"]:visible input').is_checked()
        assert not bucket.locator(f'li[data-value="{known}"] input').is_checked()
        assert page.locator('[data-bucket-op]').input_value() == custom
        bucket.locator('[data-custom-aircraft]').click()
        field.fill(custom)
        assert add.is_disabled()

        page.locator('[data-equipment-tab="Locations"]').click()
        picker = page.locator('[data-locations]')
        weapon = picker.locator('[data-location-weapon]')
        weapon.fill(custom)
        assert picker.locator('[data-location-add]').is_enabled()
        weapon.press("Enter")
        assert picker.locator('[data-location-selected] button').get_attribute("title") == custom


def test_mod_filter_follows_allow_mods_and_era_locks(config_dir, monkeypatch):
    import asyncio

    sample = FIXTURE.replace('Era = "Modern"', 'Era = "Modern"\r\nAllowMods = true')
    response = asyncio.run(_render(config_dir, monkeypatch, sample, catalog=("weapons.missiles.AIM_9X2",)))
    markup = re.sub(r"<script\b.*?</script>", "", response.text, flags=re.S)
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.set_default_timeout(3000)
        toggle = page.locator('[data-weapon-mods]')
        allow = page.locator('input[type="checkbox"][name="f.AllowMods"]')
        era = page.locator('select[name="f.Era"]')
        assert toggle.is_checked() and allow.is_checked()
        page.locator('[data-nav-section="sec-aircraft-weapons"]').click()
        toggle.uncheck()
        assert allow.is_checked() and page.locator('.cfg-save').is_disabled()
        page.locator('[data-nav-section="sec-mission-options"]').click()
        for value in ("Coldwar", "Gulfwar"):
            era.select_option(label=value)
            assert allow.is_disabled() and not toggle.is_checked()
            era.select_option(label="Modern")
            assert allow.is_enabled() and toggle.is_checked()
        allow.evaluate("el => el.click()")
        assert not toggle.is_checked()
        toggle.evaluate("el => el.click()")
        assert toggle.is_checked()
        era.select_option(label="Coldwar")
        assert not toggle.is_checked()
        page.locator('[data-discard]').click()
        assert toggle.is_checked() and allow.is_checked()


def test_location_mod_catalog_without_weapon_buckets(config_dir, monkeypatch):
    import asyncio

    sample = FIXTURE.split('-- @gui label="Forbidden Weapons All Eras"')[0] + '''
allowedPlanes = { "F-16C_50" }
WarehouseWeaponsAllowedAtAirbases = { ["Test"] = { ["weapons.bombs.RN-24"] = { "One" } } }
WarehouseWeaponLocationAirbases = { ["Test"] = { "One", "Two" } }
'''
    missile = "weapons.missiles.NEW_STORE"
    response = asyncio.run(_render(config_dir, monkeypatch, sample, catalog=(missile,)))
    assert 'id="location-weapons"' in response.text
    choices = response.text.split('id="location-weapons"', 1)[1].split('</datalist>', 1)[0]
    assert f'value="{missile}"' in choices


def test_weapon_search_both_panes_and_locations(config_dir, monkeypatch):
    import asyncio

    sample = FIXTURE.replace("weapons.bombs.OLD", "weapons.missiles.Vikhr_M") + '''
WarehouseWeaponsAllowedAtAirbases = { ["Test"] = { ["weapons.bombs.RN-24"] = { "One" } } }
WarehouseWeaponLocationAirbases = { ["Test"] = { "One", "Two" } }
'''
    response = asyncio.run(_render(config_dir, monkeypatch, sample))
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b.*?</script>", "", response.text, flags=re.S)
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.set_default_timeout(3000)
        page.locator('[data-nav-section="sec-aircraft-weapons"]').click()
        bucket = page.locator('[data-weapon="Forbidden"]')
        search = bucket.locator('[data-list-filter]')
        active = bucket.locator('[data-list="active"]')
        available = bucket.locator('[data-list="commented"]')
        for term in ("Vikhr_M", "9m127", "vikhr", "Ka-50", "Black Shark", "laser"):
            search.fill(term)
            assert active.locator('[data-weapon-current]').get_attribute('data-value') == "weapons.missiles.Vikhr_M"
            assert active.locator('[data-weapon-hit] .cfg-list-id').inner_text() == "9M127 Vikhr"
            assert active.locator('[data-list-pick]:checked').count() == 2
            assert active.locator('[data-list-none]').is_hidden()
            assert "Forbidden" in available.locator('[data-list-none]').text_content()
        for term in ("Hornet", "F-16", "GPS", "JDAM"):
            search.fill(term)
            found = available.locator('li[data-value]:visible').evaluate_all("rows => rows.map(r => r.dataset.value)")
            assert set(found) == (set(CATALOG) if term in ("Hornet", "F-16") else {"weapons.bombs.GBU_38"})
            assert active.locator('[data-weapon-hit]').count() == 0
        search.fill("weapons.")
        assert active.locator('[data-weapon-hit]').count() == 2
        first = active.locator('[data-weapon-current]').get_attribute('data-value')
        label = active.locator('[data-weapon-current] .cfg-list-id')
        assert label.get_attribute('title') == first
        assert label.evaluate("el => getComputedStyle(el, '::after').content") == "none"
        search.press("Enter")
        assert active.locator('[data-weapon-current]').get_attribute('data-value') != first
        search.press("Shift+Enter")
        assert active.locator('[data-weapon-current]').get_attribute('data-value') == first
        assert search.evaluate("el => el === document.activeElement")
        search.fill("")
        bucket.locator('[data-weapon-type]').select_option(label="Missiles")
        assert active.locator('[data-weapon-hit]').count() == 1
        bucket.locator('[data-weapon-type]').select_option(index=0)
        assert active.locator('[data-weapon-hit]').count() == 0
        assert bucket.locator('[data-remove-aircraft]').is_disabled()
        assert page.locator('.cfg-save').is_disabled()
        assert page.locator('[data-bucket-op]').count() == 0
        bucket.locator('[data-custom-aircraft]').click()
        bucket.locator('[data-list-add]').fill("GPS")
        assert bucket.locator('[data-list-op="add"]').is_disabled()
        bucket.locator('[data-weapon-suggestions] button').click()
        assert search.input_value() == "weapons.bombs.GBU_38"
        search.fill("Vikhr")
        active.locator('[data-weapon-current] input').click()
        assert available.locator('li[data-value]:visible').get_attribute('data-value') == "weapons.missiles.Vikhr_M"
        assert page.locator('[data-bucket-op]').input_value() == "weapons.missiles.Vikhr_M"
        available.locator('li[data-value]:visible input').click()
        assert active.locator('[data-weapon-current]').count() == 1
        assert page.locator('[data-bucket-op]').count() == 0
        page.locator('[data-equipment-tab="Locations"]').click()
        picker = page.locator('[data-locations]')
        picker.locator('[data-location-weapon]').fill("KA50")
        picker.locator('[data-weapon-suggestions] button').click()
        picker.locator('[data-warehouses] input').first.check()
        picker.locator('[data-location-apply]').click()
        assert 'weapons.missiles.Vikhr_M' in page.locator('input[name="location"]').input_value()


@pytest.mark.parametrize("choice", ["yes", "later"])
def test_verified_copy_waits_for_one_submit(choice):
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = """
    <form>
      <input type="radio" name="0.load_choice" value="yes" required>
      <input type="radio" name="0.load_choice" value="later" required>
      <button name="cancel" value="1" formnovalidate>Cancel</button>
      <button name="create" value="1">Create verified copies</button>
      <dialog data-batch-progress>Creating copies</dialog>
    </form>
    <script>
      // Hold the response open. Only count submissions the form actually lets through.
      window.posts = [];
      document.addEventListener("submit", event => {
        if (!event.defaultPrevented) posts.push(Object.fromEntries(new FormData(event.target, event.submitter)));
        event.preventDefault();
      });
    </script>
    """
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        create = page.locator('[name=create]')
        create.click()  # A missing required choice must not lock the page.
        page.locator('[name=cancel]').click()
        assert page.evaluate("posts") == [{"cancel": "1"}]
        assert not page.locator("dialog").is_visible()
        page.locator(f'input[value="{choice}"]').check()
        create.dblclick()
        page.keyboard.press("Escape")
        page.keyboard.press("Enter")
        create.evaluate("button => button.form.requestSubmit(button)")
        assert page.locator("dialog:modal").is_visible()
        assert page.evaluate("posts.slice(1)") == [{"0.load_choice": choice, "create": "1"}]
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
        assert not page.locator("dialog").is_visible() and not create.get_attribute("aria-busy")


def test_category_navigation_keeps_other_sections_open_and_reveals_fields(config_dir, monkeypatch):
    import asyncio

    response = asyncio.run(_render(config_dir, monkeypatch, FIXTURE))
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b.*?</script>|<link\b[^>]*>", "", response.text, flags=re.S)
    markup = markup.replace("</head>", "<style>" + _shipped_css() + "</style></head>")
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.set_default_timeout(5000)
        first = page.locator('#sec-mission-options > details')
        difficulty = page.locator('#sec-difficulty > details')
        link = page.locator('[data-nav-section="sec-difficulty"]')
        panel = page.locator('main.wrap')
        assert first.evaluate("el => el.open") and not difficulty.evaluate("el => el.open")
        link.click()
        assert first.evaluate("el => el.open") and difficulty.evaluate("el => el.open")
        assert link.get_attribute("aria-expanded") == "true"
        page.locator('#sec-ctld > details > summary').click()
        link.click()
        panel.evaluate("async el => { el.scrollTop = el.scrollHeight; "
                       "await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))) }")
        assert link.get_attribute("aria-current") == "true"
        assert difficulty.bounding_box()["y"] < panel.bounding_box()["y"] - 50
        link.click()
        assert difficulty.evaluate("el => el.open")
        assert page.locator('#sec-ctld > details[open]').count() == 1
        assert abs(difficulty.bounding_box()["y"] - panel.bounding_box()["y"]) < 5

        scaling = page.locator('[name="f.GlobalSettings.difficultyScaling.1"]')
        scaling.fill("2.00")
        difficulty.locator('summary').first.click()
        assert scaling.is_hidden() and page.locator('.cfg-save').is_enabled()
        search = page.locator('[data-settings-search]')
        search.fill("AI Spawn Speed Scaling")
        search.press("Enter")
        assert scaling.is_visible() and scaling.input_value() == "2.00"
        scaling.fill("9")
        difficulty.locator('summary').first.press("Enter")
        assert scaling.is_hidden()
        page.locator('.cfg-save').click()
        assert scaling.is_visible() and scaling.evaluate("el => el === document.activeElement")
        assert first.evaluate("el => el.open")


def test_idle_footer_follows_scroll_direction_and_stays_for_edits_and_focus(config_dir, monkeypatch):
    import asyncio

    response = asyncio.run(_render(config_dir, monkeypatch, FIXTURE))
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b.*?</script>|<link\b[^>]*>", "", response.text, flags=re.S)
    markup = markup.replace("</head>", "<style>" + _shipped_css() + "</style></head>")
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.set_default_timeout(3000)
        panel = page.locator("main.wrap")
        footer = page.locator(".cfg-foot")

        def scroll_to(top):
            panel.evaluate("async (panel, top) => { panel.scrollTop = top; "
                           "await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))) }", top)

        scroll_to(500)
        page.wait_for_function("getComputedStyle(document.querySelector('.cfg-foot')).opacity === '0'")
        assert footer.evaluate("e => getComputedStyle(e).pointerEvents") == "none"
        page.locator("[data-jump-top]").focus()
        assert footer.evaluate("e => getComputedStyle(e).opacity") == "1"
        page.keyboard.press("Shift+Tab")
        scroll_to(350)
        assert not footer.evaluate("e => e.hasAttribute('data-tucked')")
        scroll_to(600)
        assert footer.evaluate("e => e.hasAttribute('data-tucked')")
        page.locator('input[type=checkbox][name="f.PvP"]').evaluate("e => e.click()")
        assert page.locator(".cfg-save").is_enabled()
        assert not footer.evaluate("e => e.hasAttribute('data-tucked')")
        scroll_to(850)
        assert not footer.evaluate("e => e.hasAttribute('data-tucked')")
        page.locator('[data-discard]').click()
        scroll_to(100000)
        assert not footer.evaluate("e => e.hasAttribute('data-tucked')")


@pytest.mark.asyncio
async def test_inline_save_keeps_the_view_and_resets_discard_to_the_written_config(config_dir, monkeypatch):
    import asyncio

    ensure_playwright_browser()
    from playwright.async_api import async_playwright

    async def catalog():
        return CATALOG

    monkeypatch.setattr(weaponcatalog, "load_latest", catalog)
    seam = Seam().install(monkeypatch)
    seam.text = FIXTURE
    server, other = _cluster()
    other.locals["managed_by"] = ["Host A"]

    async def configs(candidate):
        assert candidate is other
        return {"Normal", "WW2"}

    monkeypatch.setattr(foothold_page.missions, "list_configs", configs)
    app = _app(config_dir, [server, other])
    async with asgi_client(app) as http, async_playwright() as driver:
        await sign_in(http, "hoster")
        editor = await http.get(foothold_page.EDITOR_PATH, params=dict(server=server.name, config="Normal"))
        markup = re.sub(r"<script\b.*?</script>|<link\b[^>]*>", "", editor.text, flags=re.S)
        markup = markup.replace("</head>", "<style>" + _shipped_css() + "</style></head>")
        browser = await driver.chromium.launch()
        page = await browser.new_page()
        page.set_default_timeout(30000)
        requests = []
        release = asyncio.Event()

        async def submit(route):
            request = route.request
            requests.append(request)
            await release.wait()
            response = await http.post(foothold_page.SAVE_PATH, content=request.post_data_buffer, headers={
                "accept": request.headers["accept"], "content-type": request.headers["content-type"]})
            await route.fulfill(status=response.status_code, content_type="application/json", body=response.content)

        await page.route("**/foothold/save", submit)
        await page.set_content(markup.replace("<head>", '<head><base href="https://test/">'))
        await page.add_script_tag(path=str(Path(foothold_page.__file__).parent / "static" / "foothold.js"))
        save = page.locator(".cfg-save")
        status = page.locator("[data-save-status]")
        editing = page.locator(".cfg-foot .fh-editing")
        label = f"Editing {server.instance.name} · {server.name}"
        assert await editing.is_visible() and await editing.text_content() == label
        panel = page.locator("main.wrap")
        search = page.locator('[data-weapon="Forbidden"] [data-list-filter]')
        weapon = page.locator('[data-list-pick][value="weapons.missiles.AIM_120"]')
        switch = page.locator('[aria-controls="fh-instance-items"]')
        menu = page.locator("#fh-instance-items")
        await switch.click()
        assert await menu.is_visible() and await menu.locator("button").count() == 2
        await page.keyboard.press("Escape")
        assert await menu.is_hidden()
        opened = page.locator('[data-section] > details[open]')
        await page.locator('#sec-mission-options > details > summary').click()
        await page.locator('#sec-ctld > details > summary').click()
        await page.locator('#sec-aircraft-weapons > details > summary').click()
        before = await opened.evaluate_all("els => els.map(el => el.parentElement.id)")
        assert set(before) == {"sec-ctld", "sec-aircraft-weapons"}
        await page.locator('[data-settings-search]').fill("Era")
        mods = page.locator('[data-weapon-mods]')
        await mods.check()
        assert await save.is_disabled()
        await search.fill("AIM-120")
        await weapon.focus()
        await weapon.click()
        await panel.evaluate("el => el.scrollTop = 850")
        top = await panel.evaluate("el => el.scrollTop")
        assert top == 850 and await save.is_enabled()
        assert await editing.is_visible() and await editing.text_content() == label
        assert await switch.is_disabled() and await page.locator("[data-change-instance]").is_disabled()
        await save.click()
        assert await status.inner_text() == "Saving…"
        assert await editing.is_visible()
        assert await save.is_disabled()
        await save.evaluate("el => el.form.requestSubmit(el)")
        await panel.evaluate("el => el.scrollTop += 30")
        assert await page.locator(".cfg-foot[data-tucked]").count() == 0
        release.set()
        await page.locator('[data-state="saved"]').wait_for()
        assert await status.inner_text() == "✓ Saved"
        assert await editing.is_visible() and await editing.text_content() == label
        assert await switch.is_enabled() and await page.locator("[data-change-instance]").is_enabled()
        assert len(requests) == len(seam.writes) == 1
        assert await panel.evaluate("el => el.scrollTop") == top + 30
        assert await opened.evaluate_all("els => els.map(el => el.parentElement.id)") == before
        assert await page.locator('[data-nav-section="sec-aircraft-weapons"][aria-current]').count() == 1
        assert await search.input_value() == "AIM-120" and await weapon.is_checked()
        assert await mods.is_checked()
        assert await page.locator('[data-settings-search]').input_value() == "Era"
        assert await save.is_disabled() and not await page.locator("[data-bucket-op]").count()
        await weapon.focus()
        await weapon.click()
        assert await status.is_hidden() and await save.is_enabled()
        await page.locator("[data-discard]").click()
        assert await weapon.is_checked() and await save.is_disabled()
        assert not await mods.is_checked()
        assert await opened.evaluate_all("els => els.map(el => el.parentElement.id)") == before
        assert await switch.is_enabled()
        await weapon.focus()
        await weapon.click()
        await page.locator('#sec-ctld > details > summary').click()
        await page.locator('#sec-aircraft-weapons > details > summary').click()
        assert await opened.count() == 0
        await save.click()
        await page.locator('[data-state="saved"]:visible').wait_for()
        assert await opened.count() == 0
        await page.locator('#sec-aircraft-weapons > details > summary').click()
        assert len(requests) == len(seam.writes) == 2 and not await weapon.is_checked()

        await weapon.focus()
        await weapon.click()
        await page.route("**/foothold/save", lambda route: route.abort(), times=1)
        await save.click()
        await page.locator('[data-state="error"]').wait_for()
        assert "could not confirm" in (await status.inner_text()).lower()
        assert await weapon.is_checked() and await save.is_enabled()
        await panel.evaluate("el => el.scrollTop = 500")
        await panel.evaluate("el => el.scrollTop = 900")
        assert await page.locator(".cfg-foot[data-tucked]").count() == 0

        seam.text += "\n-- external edit"
        await save.click()
        await page.locator('[data-state="error"]').wait_for()
        assert await status.inner_text() == foothold_page.STALE_CONFIG
        assert await weapon.is_checked() and await save.is_enabled() and await switch.is_disabled()
        assert len(seam.writes) == 2
        await page.set_viewport_size({"width": 390, "height": 844})
        assert await editing.is_visible() and await editing.text_content() == label
        await page.locator("[data-discard]").click()
        assert await editing.is_visible() and await editing.text_content() == label
        await page.set_viewport_size({"width": 1280, "height": 720})
        await switch.click()
        await page.route("**/foothold/editor?*", lambda route: route.fulfill(content_type="text/html", body=markup))
        await menu.locator("button").last.click()
        await page.wait_for_url("**/foothold/editor?server=Nevada%20Poker%20Night&config=WW2")
        await page.add_script_tag(path=str(Path(foothold_page.__file__).parent / "static" / "foothold.js"))
        assert await opened.evaluate_all("els => els.map(el => el.parentElement.id)") == ["sec-mission-options"]
        await browser.close()


@pytest.mark.asyncio
async def test_inline_save_refreshes_weapon_badges_only_when_catalog_changes(config_dir, monkeypatch, request):
    import hashlib
    import json

    ensure_playwright_browser()
    from playwright.async_api import async_playwright

    weaponcatalog.clear_cache()
    request.addfinalizer(weaponcatalog.clear_cache)
    item = "weapons.missiles.AIM_120"
    data = dict(schema=1, releaseTag="v6.7.2", weaponIds=[item], modWeapons={})
    body = json.dumps(data).encode()

    async def latest():
        return releases.parse_release(_release_body(size=len(body), digest=hashlib.sha256(body).hexdigest()))

    async def fetch(url, limit):
        assert url == _catalog_url() and limit == len(body)
        return body

    monkeypatch.setattr(releases, "latest", latest)
    monkeypatch.setattr(releases, "_fetch", fetch)
    seam = Seam().install(monkeypatch)
    seam.text = FIXTURE
    server, other = _cluster()
    app = _app(config_dir, [server, other])
    async with asgi_client(app) as http, async_playwright() as driver:
        await sign_in(http, "hoster")
        editor = await http.get(foothold_page.EDITOR_PATH, params=dict(server=server.name, config="Normal"))
        markup = re.sub(r"<script\b.*?</script>|<link\b[^>]*>", "", editor.text, flags=re.S)
        markup = markup.replace("</head>", "<style>" + _shipped_css() + "</style></head>")
        browser = await driver.chromium.launch()
        page = await browser.new_page()
        updates = []

        async def submit(route):
            post = route.request
            headers = {key: value for key, value in post.headers.items()
                       if key in ("accept", "content-type", "x-foothold-weapon-catalog")}
            response = await http.post(foothold_page.SAVE_PATH, content=post.post_data_buffer, headers=headers)
            updates.append("fh-weapon-search" in response.json()["form"])
            await route.fulfill(status=response.status_code, content_type="application/json", body=response.content)

        await page.route("**/*", lambda route: route.abort())
        await page.route("**/foothold/save", submit)
        await page.set_content(markup.replace("<head>", '<head><base href="https://test/">'))
        await page.add_script_tag(path=str(Path(foothold_page.__file__).parent / "static" / "foothold.js"))
        await page.locator("#sec-aircraft-weapons > details > summary").click()
        search = page.locator('[data-weapon="Forbidden"] [data-list-filter]')
        await search.fill("AIM-120")
        row = page.locator(f'li[data-value="{item}"]')
        mods = page.locator("[data-weapon-mods]")
        assert await row.is_visible() and not await mods.is_checked()

        # Only the MOD classification changes under the same release tag.
        body = json.dumps(data | {"modWeapons": {"missiles": ["AIM_120"]}}).encode()
        for changed in (True, False):
            await row.locator("input").click()
            await page.locator(".cfg-save").click()
            await page.locator('[data-state="saved"]').wait_for()
            assert await row.locator("[data-mod-badge]").count() == 1
            assert await row.is_hidden() == changed
            assert await row.locator("input").is_checked() == changed
            assert await search.input_value() == "AIM-120"
            await mods.check()
            assert await row.is_visible()
        assert updates == [True, False]
        assert len(seam.writes) == 2
        await browser.close()


def test_mission_badge_only_marks_a_copy_for_the_latest_destination():
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = """
    <span data-latest="https://example.invalid/latest"></span>
    <div data-mission-status data-current="Up to date" data-copied="Updated copy exists"
         data-full="Full download required" data-review="Review before copying">
      <div data-mission-release="v1.0" data-map="Kola" data-copy-releases="v1.1 v1.2"></div>
      <div data-mission-release="v1.0" data-map="Kola" data-copy-releases="v1.1"></div>
      <div data-mission-release="v1.2" data-map="Kola" data-copy-releases=""></div>
      <div data-mission-release="v1.0" data-map="Other" data-copy-releases=""></div>
    </div>
    <script>
      window.fetch = async () => Response.json({status:"available", tag:"v1.2",
        matches:[["v1.0","Kola"]], available:"Update available · v1.2"});
    </script>
    """
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.wait_for_selector("[data-mission-release] .ok", timeout=3000)
        assert page.locator("[data-mission-release] .tag").all_text_contents() == [
            "Updated copy exists", "Update available · v1.2", "Up to date", "Full download required"]


def test_background_load_results_update_in_place_per_server():
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = """
    <input id="draft">
    <script>
      window.fetch = async url => {
        if (url === 'offline') throw new Error('offline');
        return Response.json({state:url, message:url === 'failed' ? '<b>Reason</b>' : ''});
      };
    </script>
    """
    for server in ("loaded", "failed", "offline"):
        markup += """
        <div data-load-status="%s" data-words='{"loaded":"Loaded","failed":"Failed","unknown":"Check server"}'>
          <span class="dot pause"></span><strong>Loading</strong><span data-reason></span>
        </div>
        """ % server
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.locator("#draft").fill("Unsaved")
        page.locator('[data-load-status="offline"].bad').wait_for(timeout=5000)
        assert page.locator('[data-load-status="loaded"].ok strong').inner_text() == "Loaded"
        assert page.locator('[data-load-status="failed"].bad').inner_text() == "Failed · <b>Reason</b>"
        assert page.locator('[data-load-status="offline"] strong').inner_text() == "Check server"
        assert page.locator("#draft").input_value() == "Unsaved"


def test_new_markers_follow_category_and_editor_departure():
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(encoding="utf-8")
    markup = """
    <form id="foothold-form">
      <input type="hidden" name="config_revision" value="revision">
      <button type="button" data-first-addition data-label="NEW" hidden>View first addition</button>
      <nav class="cfg-nav">
        <a href="#ai" data-nav-section="ai">AI Flights</a>
        <a href="#other" data-nav-section="other">CTLD</a>
      </nav>
      <section id="ai" data-section="ai" style="min-height:100vh">
        <details class="cfg-cat" open><summary>AI Flights</summary>
        <button type="button" data-role="CAP">CAP</button>
        <div data-role-panel="red" data-role-name="CAP">
          <div data-new-items='["Mirage"]' data-search-key="RedCapPlaneEnabled">
            <input data-template-search><table><tr><td title="Mirage">Mirage</td></tr></table>
          </div>
          <div data-new-items="[]" data-search-key="BlueCapPlaneEnabled" hidden><span class="cfg-key"></span></div>
        </div>
        </details>
      </section>
      <section id="other" data-section="other" style="min-height:100vh">
        <details class="cfg-cat"><summary>CTLD</summary>
        <div data-new-items="[]" data-search-key="CTLD"><span class="cfg-key"></span></div>
        <input name="draft" value="unsaved">
        </details>
      </section>
      <button name="review_additions" value="1">Mark additions as reviewed</button>
    </form>
    <script>
      window.reviews = [];
      window.fetch = async (url, opts) => {
        reviews.push([opts.keepalive, opts.body.getAll("review_key"), opts.body.has("draft")]);
        return Response.json({ok:true});
      };
    </script>
    """
    with _BrowserPage(markup + "<script>" + script + "</script>") as page:
        page.locator('[href="#ai"]').click()
        page.locator('[data-role="CAP"]').click()
        assert page.locator('#ai .fh-added').count() == 1 and not page.evaluate("reviews")
        page.locator('[href="#other"]').click()
        page.locator('[href="#ai"] .fh-new').wait_for(state="detached", timeout=2000)
        assert not page.locator('#ai .fh-added, #ai .fh-new-dot, #ai .fh-new').count()
        assert page.locator('[href="#other"] .fh-new').count() == 1
        assert page.evaluate("reviews") == [[True, ["RedCapPlaneEnabled", "BlueCapPlaneEnabled"], False]]
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
        assert page.evaluate("reviews[1]") == [True, ["CTLD"], False]
        assert page.locator('[data-first-addition]').is_hidden()


def test_cfg_chk_shows_exactly_one_word_for_checked_and_unchecked():
    template = (Path(foothold_page.__file__).parent / "templates" / "editor.html").read_text(
        encoding="utf-8")
    assert '<span class="w on">' in template and '<span class="w off">' in template
    assert '<input type="hidden" name="f.{{ field.key }}" value="0">' in template

    html = (
        "<!doctype html><html><head><style>" + _shipped_css() + "</style></head><body>"
        '<label class="cfg-chk" id="checked-row">'
        '<input type="hidden" name="f.MessageOfTheDay.enabled" value="0">'
        '<input type="checkbox" name="f.MessageOfTheDay.enabled" value="1" checked>'
        '<span class="w on">On</span><span class="w off">Off</span>'
        "</label>"
        '<label class="cfg-chk" id="unchecked-row">'
        '<input type="hidden" name="f.AllowAdminBuy" value="0">'
        '<input type="checkbox" name="f.AllowAdminBuy" value="1">'
        '<span class="w on">On</span><span class="w off">Off</span>'
        "</label>"
        "</body></html>"
    )
    with _BrowserPage(html) as page:
        state = page.evaluate("""() => {
          const read = (id) => {
            const root = document.getElementById(id);
            return {
              on: getComputedStyle(root.querySelector('.on')).display,
              off: getComputedStyle(root.querySelector('.off')).display,
            };
          };
          return {checked: read('checked-row'), unchecked: read('unchecked-row')};
        }""")
    assert state["checked"]["on"] != "none"
    assert state["checked"]["off"] == "none"
    assert state["unchecked"]["on"] == "none"
    assert state["unchecked"]["off"] != "none"


_TABLE_HTML = (
    "<!doctype html><html><head><style>.cfg-field{display:block}</style></head><body>"
    '<form id="foothold-form" data-unsaved-pattern="{count}" data-unsaved-word="unsaved">'
    '<div class="cfg-nav"></div>'
    '<section class="cfg-cat" data-section data-section-name="Tables" id="sec-tables">'
    '<span data-section-badge hidden></span>'
    '<div class="cfg-field" data-field>'
    '<span class="cfg-badge warn" data-modified hidden>modified</span>'
    '<div class="cfg-control"><div class="cfg-tblwrap" data-table-key="Tbl">'
    '<div class="cfg-tbl"><table>'
    '<thead><tr><th>Name</th><th class="c">Enabled</th></tr></thead><tbody>'
    '<tr data-row-index="1" tabindex="0"><td>Row one</td>'
    '<td class="c"><input type="hidden" name="t.Tbl.1" value="0">'
    '<input type="checkbox" name="t.Tbl.1" value="1"></td></tr>'
    '<tr data-row-index="2" tabindex="0"><td>Row two</td>'
    '<td class="c"><input type="hidden" name="t.Tbl.2" value="0">'
    '<input type="checkbox" name="t.Tbl.2" value="1"></td></tr>'
    '<tr data-row-index="3" tabindex="0" data-row-disabled="true" aria-disabled="true">'
    '<td>Locked</td><td class="c"><input type="checkbox" disabled></td></tr>'
    '<tr hidden data-add-row-template><td><input name="add.Tbl.key"></td>'
    '<td class="c"><input type="checkbox" name="add.Tbl.enabled"></td></tr>'
    '</tbody></table></div>'
    '<div class="cfg-tblact">'
    '<button type="button" class="cfg-add" data-add-row>Add row</button>'
    '<button type="button" class="btn" data-rm-selected disabled>Remove selected</button>'
    '</div></div></div></div>'
    '<button class="cfg-save" type="button" disabled>Save</button>'
    '<div class="cfg-foot" data-pending-zero="No changes"></div>'
    '<div data-pending-summary></div>'
    '<div data-pending-break hidden></div>'
    '<button type="button" data-discard hidden>Discard</button>'
    '</section></form>'
    "<script>SCRIPT_HERE</script></body></html>"
)


def test_dirty_tracking_ignores_row_selection_and_remove_selected_dirty_tracks():
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(
        encoding="utf-8")
    with _BrowserPage(_TABLE_HTML.replace("SCRIPT_HERE", script)) as page:
        def pending():
            return page.evaluate("""() => ({
              saveDisabled: document.querySelector('.cfg-save').disabled,
              badgeHidden: document.querySelector('[data-modified]').hidden,
              summary: document.querySelector('[data-pending-summary]').textContent,
              removeDisabled: document.querySelector('[data-rm-selected]').disabled,
              selected: Array.from(document.querySelectorAll('tbody tr.is-selected'))
                .map(r => r.getAttribute('data-row-index')
                         || (r.hasAttribute('data-added-row') ? 'added' : '?')),
              ariaSelected: Array.from(document.querySelectorAll('tbody tr[aria-selected="true"]'))
                .map(r => r.getAttribute('data-row-index')
                         || (r.hasAttribute('data-added-row') ? 'added' : '?')),
              hiddenRows: Array.from(document.querySelectorAll('tbody tr[hidden]'))
                .map(r => r.getAttribute('data-row-index')),
              rmInputs: Array.from(document.querySelectorAll('input[data-rm-input="1"]'))
                .map(i => [i.name, i.value]),
              templatePresent: document.querySelector('tbody tr[data-add-row-template]') !== null,
              addedRows: document.querySelectorAll('tbody tr[data-added-row]').length,
            })""")

        initial = pending()
        assert initial["saveDisabled"] is True
        assert initial["badgeHidden"] is True
        assert initial["removeDisabled"] is True
        assert initial["templatePresent"] is False, "the add-row template is detached on init"
        assert initial["addedRows"] == 0

        page.locator('tr[data-row-index="1"] td').first.click()
        first = pending()
        assert first["selected"] == ["1"]
        assert first["ariaSelected"] == ["1"]
        assert first["removeDisabled"] is False
        assert first["saveDisabled"] is True, "selecting a row must not dirty the field"
        assert first["badgeHidden"] is True

        page.locator('tr[data-row-index="2"] td').first.click()
        second = pending()
        assert second["selected"] == ["2"], "only one row is selected at a time"
        assert second["ariaSelected"] == ["2"]
        assert second["saveDisabled"] is True

        page.locator('tr[data-row-index="2"] td').first.click()
        again = pending()
        assert again["selected"] == ["2"], "clicking the selected row keeps it selected"

        page.locator('tr[data-row-index="3"] td').first.click()
        locked = pending()
        assert locked["selected"] == ["2"], "a disabled row is not selectable"

        page.locator('[data-add-row]').click()
        added = pending()
        assert added["templatePresent"] is False
        assert added["addedRows"] == 1, "Add row clones the detached template into the tbody"
        assert added["saveDisabled"] is True, "adding a blank row must not dirty the field"
        added_id = page.evaluate("""() => {
          const row = document.querySelector('tbody tr[data-added-row]');
          row.cells[0].dispatchEvent(new MouseEvent('click', {bubbles: true}));
          return row.hasAttribute('data-added-row');
        }""")
        assert added_id is True
        added_selected = pending()
        assert added_selected["selected"] == ["added"], "the newly added row is selectable"
        assert added_selected["ariaSelected"] == ["added"]
        assert added_selected["saveDisabled"] is True, "selecting the added row must not dirty it"
        assert added_selected["badgeHidden"] is True

        page.locator('tr[data-row-index="1"]').focus()
        page.keyboard.press("Space")
        keyboard = pending()
        assert keyboard["selected"] == ["1"]
        assert keyboard["ariaSelected"] == ["1"]

        page.locator('tr[data-row-index="2"]').focus()
        page.keyboard.press("Enter")
        keyboard_second = pending()
        assert keyboard_second["selected"] == ["2"], "Enter selects the focused row"

        page.locator('input[type="checkbox"][name="t.Tbl.2"]').check()
        ticked = pending()
        assert ticked["saveDisabled"] is False, "a value checkbox must dirty on the first tick"
        assert ticked["badgeHidden"] is False
        assert ticked["summary"] == "1"

        page.locator('input[type="checkbox"][name="t.Tbl.2"]').uncheck()
        assert pending()["saveDisabled"] is True, "unticking back to the initial state clears it"

        page.locator('tr[data-row-index="2"] td').first.click()
        page.locator('[data-rm-selected]').click()
        removed = pending()
        assert removed["saveDisabled"] is False, "Remove selected dirties the field"
        assert removed["badgeHidden"] is False
        assert removed["summary"] == "1"
        assert removed["hiddenRows"] == ["2"]
        assert removed["rmInputs"] == [["rm.Tbl", "2"]]
        assert removed["selected"] == []
        assert removed["removeDisabled"] is True


def test_table_selected_row_style_uses_tokens_and_a_non_colour_cue():
    css = _shipped_css()
    selected = re.search(r'\.cfg-tbl tbody tr\.is-selected\s*\{([^}]*)\}', css, re.S)
    assert selected, "shell.css has no selected table row rule"
    rule = selected.group(1)
    assert "var(--sel-wash)" in rule
    assert "box-shadow: inset" in rule and "var(--accent)" in rule
    assert "font-weight: 600" in rule
    focus = re.search(r'\.cfg-tbl tbody tr\[tabindex="0"\]:focus-visible\s*\{([^}]*)\}', css, re.S)
    assert focus and "outline:" in focus.group(1) and "var(--accent)" in focus.group(1)
    assert 'cursor: pointer' in css
    assert 'data-row-disabled="true"' in css


_LIST_HTML = (
    "<!doctype html><html><head><style>.cfg-field{display:block}</style></head><body>"
    '<form id="foothold-form" data-unsaved-pattern="{count}" data-unsaved-word="unsaved">'
    '<div class="cfg-nav"></div>'
    '<section class="cfg-cat" data-section data-section-name="Weapons" id="sec-weapons">'
    '<span data-section-badge hidden></span>'
    '<div class="cfg-field" data-field>'
    '<span class="cfg-badge warn" data-modified hidden>modified</span>'
    '<div class="cfg-control">'
    '<div class="cfg-list" data-list-key="ForbiddWeaponsInAllEra"'
    ' data-text-selected="{n} selected" data-text-items="{count} items"'
    ' data-text-commented="{count} commented" data-text-word="commented"'
    ' data-text-select="Select {value}" data-text-select-commented="Select {value} (commented out)"'
    ' data-text-note-in="{value} is already in this list."'
    ' data-text-note-out="{value} is commented out — enable it from the list below."'
    ' data-text-note-none="No catalog match — Add takes the id as typed.">'
    '<section class="cfg-list-pane" data-list="active" aria-label="Forbidden">'
    '<div class="cfg-list-hd">'
    '<label class="cfg-list-all"><input type="checkbox" data-list-all><span>Select all</span></label>'
    '<span class="cfg-list-t">Forbidden</span>'
    '<span class="cfg-list-n" data-list-n>2 items</span>'
    '<span class="cfg-list-sel" data-list-sel hidden></span>'
    '<button type="button" class="btn" data-list-op="deactivate" disabled>Comment out selected</button>'
    '<button type="button" class="btn" data-list-op="remove" disabled>Remove selected</button>'
    '</div>'
    '<ul class="cfg-list-rows" data-list-rows>'
    '<li class="cfg-list-row" data-value="weapons.bombs.RN-24"><label class="cfg-list-pick">'
    '<input type="checkbox" data-list-pick value="weapons.bombs.RN-24">'
    '<span class="mono cfg-list-id">weapons.bombs.RN-24</span></label></li>'
    '<li class="cfg-list-row" data-value="weapons.bombs.OLD"><label class="cfg-list-pick">'
    '<input type="checkbox" data-list-pick value="weapons.bombs.OLD">'
    '<span class="mono cfg-list-id">weapons.bombs.OLD</span></label></li>'
    '<li class="cfg-list-none" data-list-none hidden>Nothing here.</li>'
    '</ul>'
    '<div class="cfg-list-add"><div class="cfg-list-find">'
    '<input type="text" class="cfg-input mono" name="sl.ForbiddWeaponsInAllEra.add" data-list-add>'
    '<ul class="cfg-opts cfg-list-pop" role="listbox" hidden>'
    '<li class="cfg-list-no" data-list-note hidden></li>'
    '<li role="option" data-value="weapons.missiles.AIM_120"><span class="mono">weapons.missiles.AIM_120</span></li>'
    '</ul></div>'
    '<button type="button" class="btn" data-list-op="add" disabled>Add</button></div>'
    '</section>'
    '<details class="cfg-list-pane quiet" data-list="commented">'
    '<summary class="cfg-list-hd cfg-list-sum"><span class="cfg-list-t">Commented out</span>'
    '<span class="cfg-list-n" data-list-n>2 commented</span></summary>'
    '<div class="cfg-list-bar">'
    '<label class="cfg-list-all"><input type="checkbox" data-list-all><span>Select all</span></label>'
    '<input type="text" class="cfg-input mono cfg-list-filter" data-list-filter>'
    '<span class="cfg-list-sel" data-list-sel hidden></span>'
    '<button type="button" class="btn" data-list-op="activate" disabled>Enable selected</button>'
    '<button type="button" class="btn" data-list-op="remove" disabled>Remove selected</button>'
    '</div>'
    '<ul class="cfg-list-rows" data-list-rows>'
    '<li class="cfg-list-row" data-value="weapons.missiles.AIM_120"><label class="cfg-list-pick">'
    '<input type="checkbox" data-list-pick value="weapons.missiles.AIM_120">'
    '<span class="cfg-list-mark">--</span><span class="mono cfg-list-id">weapons.missiles.AIM_120</span>'
    '<span class="cfg-list-w">commented</span></label></li>'
    '<li class="cfg-list-row" data-value="weapons.missiles.AIM_9X"><label class="cfg-list-pick">'
    '<input type="checkbox" data-list-pick value="weapons.missiles.AIM_9X">'
    '<span class="cfg-list-mark">--</span><span class="mono cfg-list-id">weapons.missiles.AIM_9X</span>'
    '<span class="cfg-list-w">commented</span></label></li>'
    '<li class="cfg-list-none" data-list-none hidden>No commented-out candidates.</li>'
    '</ul></details>'
    '</div></div></div>'
    '<button class="cfg-save" type="button" disabled>Save</button>'
    '<div class="cfg-foot" data-pending-zero="No changes"></div>'
    '<div data-pending-summary></div>'
    '<div data-pending-break hidden></div>'
    '<button type="button" data-discard hidden>Discard</button>'
    '</section></form>'
    "<script>SCRIPT_HERE</script></body></html>"
)


def test_string_list_selection_does_not_dirty_and_an_op_does_and_undo_clears_it():
    script = (Path(foothold_page.__file__).parent / "static" / "foothold.js").read_text(
        encoding="utf-8")
    with _BrowserPage(_LIST_HTML.replace("SCRIPT_HERE", script)) as page:
        page.evaluate(
            "document.querySelector('.cfg-list-pane[data-list=\"commented\"]').open = true")

        def state():
            return page.evaluate("""() => ({
              saveDisabled: document.querySelector('.cfg-save').disabled,
              badgeHidden: document.querySelector('[data-modified]').hidden,
              hiddenOps: Array.from(document.querySelectorAll(
                'input[data-bucket-op="1"]')).map(i => [i.name, i.value]),
              activeRows: document.querySelectorAll(
                '.cfg-list-pane[data-list="active"] .cfg-list-row').length,
              commentedRows: document.querySelectorAll(
                '.cfg-list-pane[data-list="commented"] .cfg-list-row').length,
            })""")

        initial = state()
        assert initial["saveDisabled"] is True
        assert initial["badgeHidden"] is True

        # ticking a row pick must NOT mark the field dirty
        page.locator('.cfg-list-pane[data-list="active"] input[data-list-pick]').first.check()
        ticked = state()
        assert ticked["saveDisabled"] is True
        assert ticked["badgeHidden"] is True
        assert ticked["hiddenOps"] == []

        # a real op appends the hidden deactivate input, moves the row, and marks dirty
        page.locator('.cfg-list-pane[data-list="active"] [data-list-op="deactivate"]').click()
        commented = state()
        assert commented["hiddenOps"] == [["sl.ForbiddWeaponsInAllEra.deactivate",
                                           "weapons.bombs.RN-24"]]
        assert commented["saveDisabled"] is False
        assert commented["badgeHidden"] is False
        assert commented["activeRows"] == 1
        assert commented["commentedRows"] == 3

        # undoing the move clears the hidden op and the dirty state
        page.locator('.cfg-list-pane[data-list="commented"] '
                     'li[data-value="weapons.bombs.RN-24"] input[data-list-pick]').check()
        page.locator('.cfg-list-pane[data-list="commented"] [data-list-op="activate"]').click()
        undone = state()
        assert undone["hiddenOps"] == []
        assert undone["saveDisabled"] is True
        assert undone["badgeHidden"] is True
        assert undone["activeRows"] == 2
        assert undone["commentedRows"] == 2

        # select-all only toggles the rows the filter leaves visible
        page.locator('.cfg-list-pane[data-list="commented"] [data-list-filter]').fill('AIM_120')
        page.locator('.cfg-list-pane[data-list="commented"] [data-list-all]').check()
        checked = page.evaluate("""() => Array.from(document.querySelectorAll(
            '.cfg-list-pane[data-list="commented"] .cfg-list-row')).map(
            r => [r.getAttribute('data-value'), r.querySelector('[data-list-pick]').checked, r.hidden])""")
        assert ["weapons.missiles.AIM_120", True, False] in checked
        assert ["weapons.missiles.AIM_9X", False, True] in checked
