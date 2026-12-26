"""The radar's fog of war: ``services/radar/fog.py`` and ``MizFile.options_view``.

The rule table is pinned through the **frame**, never through the filter: every case here builds a
real keyframe payload with the frame builder (``services.radar.service.Reader.snapshot``), cuts it
with ``filter_frame`` and asserts which ids the wire carries — so a filter that is right while the
frame builder forgets to apply it still fails.

Four things are pinned:

* the 4 x 7 table (four viewer kinds x seven normalised mission views), exhaustively;
* a forbidden id leaves with its track, its keyframe trail and its weapon — the trail coordinates
  are searched for in the serialised frame, not just the id;
* an unknown ``optionsView`` fails closed to map-only, and an extended table whose pilot row hides a
  unit layer degrades to allies-only (both with a warning naming the server);
* ``MizFile.options_view`` reads ``forcedOptions`` first and the ``options`` member second, and an
  extended table is exposed in editor role order.
"""
from __future__ import annotations

import json
import logging
import types
import zipfile
from datetime import datetime
from pathlib import Path

import luadata
import pytest

from core.data.const import Side
from core.mizfile import MizFile
from core.services.registry import ServiceRegistry
from core.tacview.models import Frame, Header, ObjectUpdate
from services.radar import fog
from services.radar.fog import (
    ALL,
    ALLIES,
    DECISIONS,
    DEGRADED,
    EXTENDED,
    MAP,
    NONE_ENFORCED,
    OPTIONS_VIEW,
    OWN,
    ANONYMOUS,
    GCI,
    SIGNED_IN,
    SLOTTED,
    MissionView,
    Policy,
    Viewer,
    filter_for,
    filter_frame,
    holds_grant,
    mission_view,
    viewer_for_player,
)
from services.radar.service import LIVE, Reader, ReaderSettings, Target
from services.radar.tracks import TrackStore
from services.servicebus import ServiceBus

FIXTURES = Path(__file__).parent / "fixtures" / "radar" / "miz"

#: the four objects the frame carries: one per side, plus three weapons the store keeps.
OWN_TRACK = 101
ENEMY_TRACK = 202
NEUTRAL_TRACK = 303
OWN_WEAPON = 9001
ENEMY_WEAPON = 9002
UNCOLOURED_WEAPON = 9003

#: the enemy's trail sits on coordinates of its own, so its absence can be searched for in the frame.
ENEMY_POSITION = (900_000, 900_000)


# ------------------------------------------------------------------------------------ the frame

def header() -> Header:
    """A preamble declaring the four objects; every later frame is a bare position update."""
    return Header(
        file_type="text/acmi/tacview",
        file_version="2.2",
        reference_time=datetime(2023, 7, 26, 6, 0, 0),
        properties={"ReferenceLatitude": "38.0", "ReferenceLongitude": "34.0"},
        objects=[
            ObjectUpdate(id=OWN_TRACK, properties={
                "Type": "Air+FixedWing", "Color": "Blue", "Name": "Own Jet", "Pilot": "Own",
                "Group": "Own Flight"}),
            ObjectUpdate(id=ENEMY_TRACK, properties={
                "Type": "Air+FixedWing", "Color": "Red", "Name": "Enemy Jet", "Pilot": "Enemy"}),
            ObjectUpdate(id=NEUTRAL_TRACK, properties={
                "Type": "Sea+Ship", "Color": "Grey", "Name": "Neutral Ship"}),
            ObjectUpdate(id=OWN_WEAPON, properties={"Type": "Projectile+Shell", "Color": "Blue"}),
            ObjectUpdate(id=ENEMY_WEAPON, properties={"Type": "Projectile+Shell", "Color": "Red"}),
            ObjectUpdate(id=UNCOLOURED_WEAPON,
                         properties={"Type": "Projectile+Shell", "Color": "Violet"}),
        ],
    )


def position(object_id: int, x: int, z: int, alt: int = 2000) -> ObjectUpdate:
    return ObjectUpdate(id=object_id, properties={"T": f"0|0|{alt}|0|0|90|{z}|{x}|90"})


def store() -> TrackStore:
    """A store with one blue, one red and one neutral track, three weapons and three trail dots."""
    state = TrackStore(trail_seconds=2.0, weapon_ttl=300.0)
    state.load(header())
    for step, offset in enumerate((3.0, 6.0, 9.0)):
        state.apply(Frame(offset=offset, updates=[
            position(OWN_TRACK, 1_000 + step * 100, 2_000 + step * 100),
            position(ENEMY_TRACK, ENEMY_POSITION[0] + step * 1_000,
                     ENEMY_POSITION[1] + step * 1_000),
            position(NEUTRAL_TRACK, 5_000, 6_000),
            position(OWN_WEAPON, 7_000, 8_000, alt=100),
            position(ENEMY_WEAPON, 9_000, 10_000, alt=100),
            position(UNCOLOURED_WEAPON, 11_000, 12_000, alt=100),
        ]))
    return state


def keyframe() -> dict:
    """The frame the frame builder produces for a keyframe: every track with its trail, every weapon."""
    reader = Reader("SRS-1", Target(port=42674), ReaderSettings())
    reader.store = store()
    reader.state = LIVE
    payload = reader.snapshot(keyframe=True)
    assert payload["k"] is True and len(payload["u"]) == 3 and len(payload["w"]) == 3
    return payload


FRAME = keyframe()


# ------------------------------------------------------------------------------------ the viewers

def viewer_anonymous() -> Viewer:
    return Viewer(kind=ANONYMOUS)


def viewer_signed_in() -> Viewer:
    """An identity with no slot — carrying a side, which must not be enough to see it."""
    return Viewer(kind=SIGNED_IN, side="blue")


def viewer_slotted() -> Viewer:
    return Viewer(kind=SLOTTED, side="blue", unit_ids=frozenset({OWN_TRACK}))


def viewer_gci() -> Viewer:
    return Viewer(kind=GCI, side="blue")


VIEWERS = {
    "anonymous": viewer_anonymous,
    "signed_in": viewer_signed_in,
    "slotted": viewer_slotted,
    "gci": viewer_gci,
}

#: An extended table whose pilot row shows everything and whose mask hides no layer.
OPEN_PILOT = {"f10ViewOption": "optview_all",
              "visibleUnitLayersMask": {str(index): True for index in range(1, 16)}}
OPEN_EXTENDED = (OPEN_PILOT,)

EVERY_TRACK = {OWN_TRACK, ENEMY_TRACK, NEUTRAL_TRACK}
EVERY_WEAPON = {OWN_WEAPON, ENEMY_WEAPON, UNCOLOURED_WEAPON}
NOTHING = set()

#: The table, as the frame proves it: (viewer kind, decision) -> (track ids, weapon ids).
#: GCI is a widening grant, so it answers every track in every view; a viewer in a slot on a blue
#: aircraft sees blue and neutrals under an allies rule, and its own id under an own-aircraft rule.
TABLE = {
    (ANONYMOUS, ALL): (EVERY_TRACK, EVERY_WEAPON),
    (ANONYMOUS, ALLIES): (NOTHING, NOTHING),
    (ANONYMOUS, OWN): (NOTHING, NOTHING),
    (ANONYMOUS, MAP): (NOTHING, NOTHING),
    (ANONYMOUS, EXTENDED): (NOTHING, NOTHING),
    (ANONYMOUS, DEGRADED): (NOTHING, NOTHING),
    (ANONYMOUS, NONE_ENFORCED): (NOTHING, NOTHING),

    (SIGNED_IN, ALL): (EVERY_TRACK, EVERY_WEAPON),
    (SIGNED_IN, ALLIES): (NOTHING, NOTHING),
    (SIGNED_IN, OWN): (NOTHING, NOTHING),
    (SIGNED_IN, MAP): (NOTHING, NOTHING),
    (SIGNED_IN, EXTENDED): (NOTHING, NOTHING),
    (SIGNED_IN, DEGRADED): (NOTHING, NOTHING),
    (SIGNED_IN, NONE_ENFORCED): (NOTHING, NOTHING),

    (SLOTTED, ALL): (EVERY_TRACK, EVERY_WEAPON),
    (SLOTTED, ALLIES): ({OWN_TRACK, NEUTRAL_TRACK}, {OWN_WEAPON}),
    (SLOTTED, OWN): ({OWN_TRACK}, {OWN_WEAPON}),
    (SLOTTED, MAP): (NOTHING, NOTHING),
    (SLOTTED, EXTENDED): (EVERY_TRACK, EVERY_WEAPON),
    (SLOTTED, DEGRADED): ({OWN_TRACK, NEUTRAL_TRACK}, {OWN_WEAPON}),
    (SLOTTED, NONE_ENFORCED): ({OWN_TRACK, NEUTRAL_TRACK}, {OWN_WEAPON}),

    (GCI, ALL): (EVERY_TRACK, EVERY_WEAPON),
    (GCI, ALLIES): (EVERY_TRACK, EVERY_WEAPON),
    (GCI, OWN): (EVERY_TRACK, EVERY_WEAPON),
    (GCI, MAP): (EVERY_TRACK, EVERY_WEAPON),
    (GCI, EXTENDED): (EVERY_TRACK, EVERY_WEAPON),
    (GCI, DEGRADED): (EVERY_TRACK, EVERY_WEAPON),
    (GCI, NONE_ENFORCED): (EVERY_TRACK, EVERY_WEAPON),
}


def view(decision: str) -> MissionView:
    """A ``MissionView`` for one decision; the extended one carries an open pilot row."""
    return MissionView(decision, "optview_extended" if decision in (EXTENDED, DEGRADED) else decision,
                       OPEN_EXTENDED if decision == EXTENDED else ())


def cut(decision: str, viewer: Viewer, policy: Policy | None = None) -> dict:
    return filter_frame(FRAME, filter_for(viewer, view(decision), policy))


def ids(payload: dict) -> tuple[set[int], set[int]]:
    return {track["id"] for track in payload["u"]}, {weapon["id"] for weapon in payload["w"]}


# ------------------------------------------------------------------- 1. the table, exhaustively

def test_the_table_covers_every_viewer_and_every_decision():
    """THE SHAPE OF THE TABLE: four viewer kinds x seven decisions, and nothing left unpinned."""
    assert len(DECISIONS) == 7
    assert set(VIEWERS) == {"anonymous", "signed_in", "slotted", "gci"}
    assert set(TABLE) == {(kind, decision) for kind in VIEWERS for decision in DECISIONS}
    assert set(OPTIONS_VIEW.values()) <= set(DECISIONS)


@pytest.mark.parametrize("kind", list(VIEWERS))
@pytest.mark.parametrize("decision", DECISIONS)
def test_the_4x7_table_reaches_the_frame(kind, decision):
    """ONE CELL OF THE TABLE: the frame carries exactly the ids this viewer may see.

    Asserted on the frame the frame builder produced, so a filter that is correct while the cut is
    not applied still fails here.
    """
    expected_tracks, expected_weapons = TABLE[(kind, decision)]

    frame = cut(decision, VIEWERS[kind]())

    tracks, weapons = ids(frame)
    assert tracks == expected_tracks, f"{kind} x {decision}: forbidden tracks on the wire"
    assert weapons == expected_weapons, f"{kind} x {decision}: forbidden weapons on the wire"
    assert frame["fog"] == filter_for(VIEWERS[kind](), view(decision)).label


@pytest.mark.parametrize("decision", DECISIONS)
def test_no_forbidden_id_appears_anywhere_in_the_frame(decision):
    """The whole serialised frame is searched, so neither a trail coordinate nor a stray id leaks."""
    frame = cut(decision, viewer_slotted())
    allowed_tracks, allowed_weapons = TABLE[(SLOTTED, decision)]
    text = json.dumps(frame)

    for object_id in (OWN_TRACK, ENEMY_TRACK, NEUTRAL_TRACK):
        if object_id not in allowed_tracks:
            assert f'"id": {object_id}' not in text, f"{decision}: track {object_id} on the wire"
    for object_id in (OWN_WEAPON, ENEMY_WEAPON, UNCOLOURED_WEAPON):
        if object_id not in allowed_weapons:
            assert f'"id": {object_id}' not in text, f"{decision}: weapon {object_id} on the wire"
    if ENEMY_TRACK not in allowed_tracks:
        for step in range(3):
            point = [ENEMY_POSITION[0] + step * 1_000, ENEMY_POSITION[1] + step * 1_000]
            assert json.dumps(point).replace(" ", "") not in text.replace(" ", ""), \
                f"{decision}: the enemy's trail point {point} is on the wire"


def test_an_allowed_track_keeps_its_own_trail():
    """The other half of the trail rule: a track the filter draws still carries its history."""
    frame = cut(ALLIES, viewer_slotted())
    own = next(track for track in frame["u"] if track["id"] == OWN_TRACK)

    assert len(own["t"]) == 3, "a keyframe's trail of an allowed track is sent"


def test_the_frame_keeps_its_envelope():
    """Fog cuts the arrays; it never rewrites the epoch, the state or the keyframe flag."""
    frame = cut(ALLIES, viewer_slotted())

    for key in ("e", "st", "age", "k"):
        assert frame[key] == FRAME[key]


# ---------------------------------------------------------------- 2. the mission's stored value

def test_unknown_options_view_fails_closed_to_map(caplog):
    """A value this build does not know is map-only: never the permissive reading."""
    with caplog.at_level(logging.WARNING, logger="services.radar.fog"):
        answer = mission_view("optview_something_new", server="SRS-1")

    assert answer.decision == MAP
    assert answer.stored == "optview_something_new"
    frame = filter_frame(FRAME, filter_for(viewer_slotted(), answer))
    assert ids(frame) == (NOTHING, NOTHING)
    assert "SRS-1" in caplog.text and "optview_something_new" in caplog.text


@pytest.mark.parametrize("stored,decision", [
    ("optview_all", ALL),
    ("optview_allies", ALLIES),
    ("optview_onlyallies", ALLIES),
    ("optview_myaircraft", OWN),
    ("optview_onlymap", MAP),
])
def test_every_known_stored_value_is_normalised(stored, decision):
    """The six stored values, each to the one decision it stands for — both allies spellings too."""
    assert mission_view(stored).decision == decision


def test_no_stored_value_is_none_enforced():
    """A mission without a view is not map-only: the operator's fallback decides, and it is named."""
    answer = mission_view(None)

    assert answer.decision == NONE_ENFORCED
    assert answer.enforced is False
    assert filter_for(viewer_slotted(), answer, Policy(f10_fallback=ALL)).own_ids is None


@pytest.mark.parametrize("fallback,expected", [
    (ALL, (EVERY_TRACK, EVERY_WEAPON)),
    (ALLIES, ({OWN_TRACK, NEUTRAL_TRACK}, {OWN_WEAPON})),
    (OWN, ({OWN_TRACK}, {OWN_WEAPON})),
    (MAP, (NOTHING, NOTHING)),
])
def test_the_fallback_rule_is_the_configs(fallback, expected):
    """``viewers.f10_fallback`` decides a mission that enforces nothing, and only that."""
    frame = filter_frame(FRAME, filter_for(viewer_slotted(), mission_view(None),
                                           Policy(f10_fallback=fallback)))

    assert ids(frame) == expected


def test_extended_reads_the_pilot_rows_option():
    """v1 interprets ONE row: the pilot's ``f10ViewOption``."""
    rows = ({"f10ViewOption": "optview_myaircraft", "visibleUnitLayersMask": OPEN_PILOT[
        "visibleUnitLayersMask"]},) + OPEN_EXTENDED * 5
    answer = mission_view("optview_extended", rows)

    assert answer.decision == EXTENDED
    frame = filter_frame(FRAME, filter_for(viewer_slotted(), answer))
    assert ids(frame) == ({OWN_TRACK}, {OWN_WEAPON})


def test_extended_with_a_hidden_pilot_layer_degrades_to_allies(caplog):
    """A ``false`` in the pilot row's ``visibleUnitLayersMask`` names a layer we cannot interpret."""
    mask = {str(index): True for index in range(1, 16)} | {"7": False}
    rows = ({"f10ViewOption": "optview_all", "visibleUnitLayersMask": mask},) + OPEN_EXTENDED * 5

    with caplog.at_level(logging.WARNING, logger="services.radar.fog"):
        answer = mission_view("optview_extended", rows, server="SRS-1")

    assert answer.decision == DEGRADED
    frame = filter_frame(FRAME, filter_for(viewer_slotted(), answer))
    assert ids(frame) == ({OWN_TRACK, NEUTRAL_TRACK}, {OWN_WEAPON}), "the degradation is allies-only"
    assert "SRS-1" in caplog.text


@pytest.mark.parametrize("extended", [None, (), {}, ({"f10ViewOption": "optview_all"},)])
def test_extended_that_cannot_be_read_degrades_whatever_it_looks_like(extended):
    """No pilot row, or a pilot row with no mask, is unprovable — so allies-only, never all."""
    maskless = extended == ({"f10ViewOption": "optview_all"},)

    answer = mission_view("optview_extended", extended)

    assert answer.decision == DEGRADED, (extended, maskless)


def test_a_mask_that_hides_nothing_is_not_degraded():
    """The positive control: the same shape with every layer visible stays extended."""
    assert mission_view("optview_extended", OPEN_EXTENDED).decision == EXTENDED


def test_a_hidden_layer_on_a_row_the_radar_does_not_read_does_not_degrade():
    """Only the pilot row is interpreted; a spectator row's hidden layer cannot change that view."""
    rows = (OPEN_PILOT,
            {"f10ViewOption": "optview_onlymap",
             "visibleUnitLayersMask": dict.fromkeys((str(index) for index in range(1, 16)), False)},
            OPEN_PILOT, OPEN_PILOT, OPEN_PILOT, OPEN_PILOT)

    assert mission_view("optview_extended", rows).decision == EXTENDED


def test_a_lua_map_shaped_extended_table_is_read_in_index_order():
    """Lua writes the six rows as a 1-based map; the read order is the editor's role order."""
    rows = {str(index): dict(OPEN_PILOT) for index in range(1, 7)}
    rows["1"] = {"f10ViewOption": "optview_myaircraft",
                 "visibleUnitLayersMask": OPEN_PILOT["visibleUnitLayersMask"]}

    answer = mission_view("optview_extended", rows)

    assert answer.decision == EXTENDED
    assert answer.pilot is not None and answer.pilot["f10ViewOption"] == "optview_myaircraft"
    assert len(answer.extended) == 6


# ------------------------------------------------------------------------- 3. the operator's floor

def test_an_unslotted_viewer_follows_the_mission_whatever_the_sign_in():
    """Not signed in and signed in without a slot are ONE rule: the mission's all-tracks picture."""
    for viewer in (viewer_anonymous(), viewer_signed_in()):
        assert ids(cut(ALL, viewer)) == (EVERY_TRACK, EVERY_WEAPON)
        assert ids(cut(ALLIES, viewer)) == (NOTHING, NOTHING)
        assert ids(cut(OWN, viewer)) == (NOTHING, NOTHING)


@pytest.mark.parametrize("decision", DECISIONS)
def test_the_unslotted_override_all_shows_every_track_on_every_mission(decision):
    """``unslotted: all`` is an override: the mission's F10 view does not cap it."""
    policy = Policy(unslotted=ALL)
    for viewer in (viewer_anonymous(), viewer_signed_in()):
        frame = cut(decision, viewer, policy)
        assert ids(frame) == (EVERY_TRACK, EVERY_WEAPON), f"{decision}: {frame}"
        assert frame["fog"] == fog.PUBLIC_LABELS[ALL]


@pytest.mark.parametrize("decision", DECISIONS)
def test_the_unslotted_override_side_shows_one_coalition_on_every_mission(decision):
    """``unslotted: blue`` / ``red`` show that coalition plus neutrals, whatever the mission says."""
    blue = cut(decision, viewer_anonymous(), Policy(unslotted="blue"))
    red = cut(decision, viewer_signed_in(), Policy(unslotted="red"))

    assert ids(blue) == ({OWN_TRACK, NEUTRAL_TRACK}, {OWN_WEAPON}), f"{decision}: {blue}"
    assert blue["fog"] == fog.PUBLIC_LABELS["blue"]
    assert ids(red) == ({ENEMY_TRACK, NEUTRAL_TRACK}, {ENEMY_WEAPON}), f"{decision}: {red}"
    assert red["fog"] == fog.PUBLIC_LABELS["red"]


def test_the_unslotted_override_leaves_slotted_and_gci_viewers_alone():
    """The override is only for a viewer not in a slot: a pilot and a grant holder keep their rule."""
    policy = Policy(unslotted="red")

    assert ids(cut(ALLIES, viewer_slotted(), policy)) == ({OWN_TRACK, NEUTRAL_TRACK}, {OWN_WEAPON})
    assert ids(cut(MAP, viewer_gci(), policy)) == (EVERY_TRACK, EVERY_WEAPON)


def test_a_spectators_side_is_not_a_slot():
    """``side`` alone must never widen: a spectator who picked blue sees what a spectator sees."""
    spectator = Viewer(kind=SIGNED_IN, side="blue")

    assert ids(filter_frame(FRAME, filter_for(spectator, view(ALLIES)))) == (NOTHING, NOTHING)
    assert fog.viewer_for_player(types.SimpleNamespace(active=False, side=Side.BLUE)).slotted is False


@pytest.mark.parametrize("side,decision", [
    (Side.UNKNOWN, SIGNED_IN),
    (Side.NEUTRAL, SIGNED_IN),
    (Side.RED, SIGNED_IN),
    (Side.BLUE, SIGNED_IN),
    ("red", SIGNED_IN),
    (None, SIGNED_IN),
])
def test_an_inactive_player_is_never_in_a_slot_whatever_its_side(side, decision):
    """THE PIN: ``active`` is the whole difference; a spectator picks a coalition and keeps it."""
    player = types.SimpleNamespace(active=False, side=side)

    assert viewer_for_player(player).kind == decision
    assert viewer_for_player(player).slotted is False


@pytest.mark.parametrize("side,expected", [(Side.BLUE, "blue"), (Side.RED, "red"),
                                           ("blue", "blue"), ("RED", "red")])
def test_an_active_player_on_a_coalition_is_in_a_slot(side, expected):
    player = types.SimpleNamespace(active=True, side=side)

    answer = viewer_for_player(player, unit_ids=(OWN_TRACK,))

    assert answer.kind == SLOTTED and answer.side == expected
    assert answer.unit_ids == frozenset({OWN_TRACK})


@pytest.mark.parametrize("side", [Side.NEUTRAL, Side.UNKNOWN])
def test_an_active_player_on_the_neutrals_is_not_in_a_slot(side):
    """Heading for the neutrals is a spectator's choice, not a coalition slot."""
    assert viewer_for_player(types.SimpleNamespace(active=True, side=side)).kind == SIGNED_IN


def test_a_slotted_viewer_with_no_own_id_draws_only_weapons():
    """``optview_myaircraft`` without a known own unit fails closed to nothing on the track layer."""
    viewer = Viewer(kind=SLOTTED, side="blue")

    assert ids(filter_frame(FRAME, filter_for(viewer, view(OWN)))) == (NOTHING, {OWN_WEAPON})


def test_the_gci_grant_can_be_narrowed_to_allies_by_config():
    """``viewers.gci.view: allies`` narrows the grant to the holder's own coalition."""
    frame = filter_frame(FRAME, filter_for(viewer_gci(), view(MAP), Policy(gci_view=ALLIES)))

    assert ids(frame) == ({OWN_TRACK, NEUTRAL_TRACK}, {OWN_WEAPON})


def test_the_gci_grant_without_a_side_draws_nothing():
    """A grant that is narrowed to allies still needs a coalition to narrow to."""
    frame = filter_frame(FRAME, filter_for(Viewer(kind=GCI), view(ALL),
                                           Policy(gci_view=ALLIES)))

    assert ids(frame) == (NOTHING, NOTHING)


def test_the_grant_is_decided_on_the_identity_s_roles_and_ucids():
    """``viewers.gci.roles`` is the only thing that can widen past the mission's own F10 view, so it
    has to be read from the identity's live roles — and a name typed in another case is the same
    role."""
    policy = Policy.from_config({"viewers": {"gci": {"roles": ["DCS Admin", "Tester"],
                                                     "ucids": ["abc123"]}}})

    assert policy.gci_roles == frozenset({"dcs admin", "tester"})
    assert holds_grant(roles=["Tester"], policy=policy)
    assert holds_grant(roles=["tester"], policy=policy)
    assert holds_grant(ucids=["ABC123"], policy=policy)
    assert not holds_grant(roles=["Admin"], policy=policy)
    assert not holds_grant(roles=["Tester"])          # nothing declared, nothing granted
    assert not holds_grant(roles=["Tester"], policy=Policy(gci_view=ALL))


def test_a_grant_holder_sees_every_track_on_a_map_only_mission():
    """The grant is a widening exception: a mission that shows only the map does not cap it."""
    policy = Policy.from_config({"viewers": {"gci": {"roles": ["Tester"], "view": "all"}}})
    viewer = Viewer(kind=GCI, name="Special K")

    frame = filter_for(viewer, view(MAP), policy)
    assert frame.all_sides, frame.label


@pytest.mark.parametrize("settings,expected", [
    ({}, Policy()),
    ({"viewers": {"unslotted": "all", "f10_fallback": "own", "gci": {"view": "allies"}}},
     Policy(unslotted=ALL, f10_fallback=OWN, gci_view=ALLIES)),
    ({"viewers": {"unslotted": "blue"}}, Policy(unslotted="blue")),
    ({"viewers": {"unslotted": "red"}}, Policy(unslotted="red")),
    ({"viewers": {"unslotted": "nonsense", "f10_fallback": "nonsense"}}, Policy()),
    (None, Policy()),
])
def test_the_policy_reads_the_viewers_block(settings, expected):
    assert Policy.from_config(settings) == expected


# ---------------------------------------------------------------------------- 4. the gone list

def test_an_unfiltered_frame_passes_the_gone_list():
    """Nothing is forbidden on an unfiltered picture, so a removal needs no memory."""
    payload = dict(FRAME, g=[ENEMY_TRACK, 424242])

    frame = filter_frame(payload, filter_for(viewer_slotted(), view(ALL)))

    assert frame["g"] == [ENEMY_TRACK, 424242]


def test_a_filtered_frame_removes_only_what_the_connection_was_sent():
    """An id the connection never received needs no removal, and naming it would reveal that it existed."""
    known: set[int] = set()
    policy = Policy()

    first = filter_frame(FRAME, filter_for(viewer_slotted(), view(ALLIES), policy), known=known)
    assert ids(first)[0] == {OWN_TRACK, NEUTRAL_TRACK}
    assert ENEMY_TRACK not in known

    gone = filter_frame(dict(FRAME, u=[], w=[], g=[OWN_TRACK, ENEMY_TRACK]),
                        filter_for(viewer_slotted(), view(ALLIES), policy), known=known)

    assert gone["g"] == [OWN_TRACK], "the delivered id is removed; the never-sent one is not named"
    assert OWN_TRACK not in known


def test_a_filtered_frame_without_memory_sends_no_gone_list():
    """Without the connection's own set, a filtered frame states no removals at all."""
    frame = filter_frame(dict(FRAME, u=[], w=[], g=[OWN_TRACK]), filter_for(viewer_slotted(),
                                                                           view(ALLIES)))

    assert frame["g"] == []


# ---------------------------------------------------------------------- 5. MizFile.options_view

@pytest.fixture
def miz_service(monkeypatch, tmp_path):
    """A ``ServiceBus`` whose node points at an empty install, so ``MizFile`` can be built here."""
    node = types.SimpleNamespace(name="dcs-a-01", master=True, dcs_version="2.9.14",
                                 locals={"DCS": {"installation": str(tmp_path)}}, instances={})

    def fake_get(cls, target):
        return types.SimpleNamespace(node=node) if target is ServiceBus else None

    monkeypatch.setattr(ServiceRegistry, "get", classmethod(fake_get))
    return node


def opened(name: str) -> MizFile:
    return MizFile(str(FIXTURES / name))


def test_forced_options_wins_over_the_options_member(miz_service):
    """THE DOUBLE STORAGE: the mission enforces ``optview_all`` and defaults to ``optview_onlymap``."""
    miz = opened("optview_all.miz")

    assert miz.options_view == "optview_all"
    assert miz.difficulty["optionsView"] == "optview_onlymap", "the fixture really carries both"
    assert mission_view(miz.options_view).decision == ALL


def test_the_options_member_is_read_when_the_mission_enforces_no_view(miz_service):
    """A mission that forces no view states one in its own ``options`` member."""
    miz = opened("optview_myaircraft.miz")

    assert "optionsView" not in miz.forcedOptions, "the fixture really has no forced view"
    assert miz.options_view == "optview_myaircraft"
    assert mission_view(miz.options_view).decision == OWN


def test_a_mission_with_no_view_answers_none(miz_service, tmp_path):
    """``None`` is "not enforced", which is a different answer from ``optview_onlymap``."""
    path = tmp_path / "NoView.miz"
    with zipfile.ZipFile(path, "w") as zout:
        zout.writestr("mission", "mission = " + luadata.serialize(
            {"theatre": "Caucasus", "forcedOptions": {"fuel": False}}, "utf-8"))
        zout.writestr("options", "options = " + luadata.serialize(
            {"difficulty": {"fuel": False}}, "utf-8"))
        zout.writestr("warehouses", "warehouses = {}")
    miz = MizFile(str(path))

    assert miz.options_view is None
    assert mission_view(miz.options_view).decision == NONE_ENFORCED


def test_the_extended_table_is_exposed_in_role_order(miz_service):
    """Six rows, pilot first, each with its option and its stored mask — and nothing invented."""
    miz = opened("optview_extended.miz")

    rows = miz.options_view_extended

    assert len(rows) == 6, "the editor's six roles"
    assert [row["f10ViewOption"] for row in rows] == ["optview_all"] * 6
    assert rows[0]["visibleUnitLayersMask"]["7"] is True, "the pilot row hides nothing"
    assert rows[4]["visibleUnitLayersMask"]["7"] is False, "the spectator row hides layer 7"


def test_the_extended_fixture_keeps_the_pilots_view(miz_service):
    """The fixture's own answer end to end: its spectator row does not narrow the pilot's mission."""
    miz = opened("optview_extended.miz")

    answer = mission_view(miz.options_view, miz.options_view_extended, server="SRS-1")

    assert miz.options_view == "optview_extended"
    assert answer.decision == EXTENDED
    assert fog.pilot_decision(answer) == ALL


def test_a_mission_without_an_extended_table_answers_an_empty_list(miz_service):
    assert opened("optview_all.miz").options_view_extended == []


# --------------------------------------------------------------- a controller per coalition

SIDES = {"viewers": {"gci": {"view": "all",
                             "blue": {"roles": ["Blue GCI"]},
                             "red": {"roles": ["Red GCI"]}}}}


def test_a_blue_controller_keeps_its_own_callsigns_and_reads_the_enemy_as_a_type() -> None:
    """A blue and a red controller are two jobs. Both see the whole picture; only your own side's
    callsigns are yours to read, because a callsign is how you talk to your own flight."""
    from services.radar.fog import Policy, Viewer, filter_frame, filter_for, grant_side

    policy = Policy.from_config(SIDES)
    assert grant_side(["Blue GCI"], (), policy) == "blue"
    assert grant_side(["Red GCI"], (), policy) == "red"
    assert grant_side(["Someone else"], (), policy) is None

    frame = {"u": [{"id": 1, "c": "blue", "n": "VIPER 21", "t": "air"},
                   {"id": 2, "c": "red", "n": "BANDIT 01", "t": "air"}], "w": [], "g": []}
    rule = filter_for(Viewer(kind="gci", side="blue"), "all", policy)
    rows = {row["id"]: row for row in filter_frame(frame, rule)["u"]}

    assert rows[1]["fo"] == "friendly" and rows[1]["n"] == "VIPER 21"
    assert rows[2]["fo"] == "hostile" and "n" not in rows[2]
    assert rows[2]["t"] == "air", "the enemy keeps the type, which is what the shape shows"
