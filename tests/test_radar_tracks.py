"""The radar track store in ``services/radar/tracks.py``.

The store is a pure state machine over ``core.tacview`` frames: every pin here builds the frames
by hand, except the last two, which read the trimmed Caucasus recording in
``tests/fixtures/radar/caucasus-30s.acmi``.

``T=`` carries up to nine fields, and the ACMI 2.2 format defines four layouts over them (3, 5, 6
and 9 fields). A line may omit any value that did not change, so a short line is read in the layout
its own object established — a 5-field line from an aircraft means ``lon|lat|alt|roll|pitch``, while
a 5-field line from an object that never rotated means ``lon|lat|alt|U|V``.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import pytest

from core.tacview import open_acmi, iter_frames, read_header
from core.tacview.models import Frame, Header, ObjectUpdate
from services.radar.tracks import (
    COLOR_SIDES,
    TRANSFORM_LAYOUTS,
    WEAPON_TYPE_MARKERS,
    Track,
    TrackStore,
    Weapon,
    side_of,
)

FIXTURE = Path(__file__).parent / "fixtures" / "radar" / "caucasus-30s.acmi"

#: A full nine-field transform for an aircraft: lon|lat|alt|roll|pitch|yaw|U|V|heading.
FULL = "0.5|1.25|3000|0|0|90|500000|-250000|90"


def header(reference_lat: float = 38.0, reference_lon: float = 34.0,
           objects: list[ObjectUpdate] | None = None) -> Header:
    return Header(
        file_type="text/acmi/tacview",
        file_version="2.2",
        reference_time=datetime(2023, 7, 26, 6, 0, 0),
        properties={"ReferenceLatitude": str(reference_lat),
                    "ReferenceLongitude": str(reference_lon)},
        objects=list(objects or []),
    )


def update(object_id: int, **properties: str) -> ObjectUpdate:
    """One object line; a synthetic object is an aircraft unless the test says otherwise."""
    properties.setdefault("Type", "Air+FixedWing")
    return ObjectUpdate(id=object_id, properties=dict(properties))


def deletion(object_id: int) -> ObjectUpdate:
    return ObjectUpdate(id=object_id, deleted=True)


def frame(offset: float, *updates: ObjectUpdate) -> Frame:
    return Frame(offset=offset, updates=list(updates))


def store(**kwargs) -> TrackStore:
    return TrackStore(header(), **kwargs)


# --------------------------------------------------------------------------- #
# Partial transforms


def test_a_partial_transform_keeps_the_values_its_line_omits() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T=FULL)))
    subject.apply(frame(2.0, update(0x10, T="0.75|1.5|3100")))

    track = subject.tracks[0x10]
    assert (track.lon, track.lat, track.alt) == pytest.approx((34.75, 39.5, 3100.0))
    assert (track.x, track.z, track.hdg) == pytest.approx((-250000.0, 500000.0, 90.0))


def test_a_short_transform_of_a_rotating_object_is_not_world_coordinates() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T=FULL)))
    # nine-field layout: the fifth and sixth values are pitch and yaw, not U and V
    subject.apply(frame(2.0, update(0x10, T="0.5|1.25||12|3.5")))

    track = subject.tracks[0x10]
    assert (track.x, track.z) == pytest.approx((-250000.0, 500000.0))
    assert track.hdg == pytest.approx(90.0)


def test_world_coordinates_of_an_object_that_never_rotated_are_read_from_fields_four_and_five() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x20, T="9.45|5.42|2000|746891.62|-137204.3")))

    track = subject.tracks[0x20]
    assert (track.z, track.x) == pytest.approx((746891.62, -137204.3))
    assert track.alt == pytest.approx(2000.0)


def test_an_empty_slot_leaves_its_field_alone() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T="0.5|1.25|3000|0|0|90|500000|-250000|90")))
    subject.apply(frame(2.0, update(0x10, T="0.5|1.25|||45|90|500000|-250000|90")))

    track = subject.tracks[0x10]
    assert track.alt == pytest.approx(3000.0)
    assert (track.x, track.z) == pytest.approx((-250000.0, 500000.0))


def test_the_layouts_the_store_reads_are_the_four_the_format_defines() -> None:
    assert sorted(TRANSFORM_LAYOUTS) == [3, 5, 6, 9]
    assert TRANSFORM_LAYOUTS[9][6:8] == ("u", "v")
    assert TRANSFORM_LAYOUTS[5][3:5] == ("u", "v")


# --------------------------------------------------------------------------- #
# Reference


def test_a_transform_is_relative_to_the_preamble_reference() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T=FULL)))

    track = subject.tracks[0x10]
    assert subject.reference == (38.0, 34.0)
    assert (track.lat, track.lon) == pytest.approx((39.25, 34.5))


# --------------------------------------------------------------------------- #
# Colour


def test_color_names_the_side_and_coalition_is_never_read() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T=FULL, Color="Blue", Coalition="Enemies")))
    subject.apply(frame(1.0, update(0x11, T=FULL, Color="Red", Coalition="Allies")))
    subject.apply(frame(1.0, update(0x12, T=FULL, Color="Grey", Coalition="Neutrals")))

    assert subject.tracks[0x10].color == "blue"
    assert subject.tracks[0x10].side == COLOR_SIDES["blue"]
    assert subject.tracks[0x11].side == COLOR_SIDES["red"]
    assert subject.tracks[0x12].side == COLOR_SIDES["grey"]
    assert "coalition" not in {name for name in Track.__dataclass_fields__}


def test_an_unknown_colour_is_its_own_side_and_not_a_neutral() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T=FULL, Color="Orange")))

    assert subject.tracks[0x10].color == "orange"
    assert subject.tracks[0x10].side == "unknown"
    assert side_of(None) == "unknown"


# --------------------------------------------------------------------------- #
# Deletion


def test_deleting_an_id_removes_the_track_and_its_trail() -> None:
    subject = store(trail_seconds=0.1)
    subject.apply(frame(1.0, update(0x10, T=FULL)))
    subject.apply(frame(2.0, update(0x10, T="0.5|1.25|3000|0|0|90|501000|-250000|90")))
    assert len(subject.tracks[0x10].trail) == 2

    delta = subject.apply(frame(3.0, deletion(0x10)))

    assert 0x10 not in subject.tracks
    assert delta.gone == [0x10]


def test_deleting_an_id_removes_the_weapon() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x30, T="0.5|1.25|3000", Type="Projectile+Shell")))
    assert 0x30 in subject.weapons

    delta = subject.apply(frame(2.0, deletion(0x30)))

    assert 0x30 not in subject.weapons
    assert delta.gone == [0x30]


def test_a_frame_reports_the_ids_it_changed_and_the_ids_it_removed() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T=FULL), update(0x11, T=FULL)))
    delta = subject.apply(frame(2.0, update(0x10, T=FULL), deletion(0x11)))

    assert delta.tracks == [0x10]
    assert delta.gone == [0x11]
    assert delta.epoch == subject.epoch


# --------------------------------------------------------------------------- #
# Trail ring buffer


def test_the_trail_is_a_ring_buffer_of_trail_samples() -> None:
    subject = store(trail_samples=3, trail_seconds=1.0)
    for step in range(5):
        subject.apply(frame(float(step), update(0x10, T=f"0.5|1.25|{1000 + step}|0|0|90|{500000 + step}|-250000|90")))

    trail = list(subject.tracks[0x10].trail)
    assert len(trail) == 3
    assert trail == [(-250000.0, 500002.0), (-250000.0, 500003.0), (-250000.0, 500004.0)]


def test_a_trail_sample_is_taken_at_most_once_per_trail_seconds() -> None:
    subject = store(trail_samples=15, trail_seconds=2.0)
    for offset in (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 4.0):
        subject.apply(frame(offset, update(0x10, T=f"0.5|1.25|3000|0|0|90|{500000 + offset}|-250000|90")))

    trail = list(subject.tracks[0x10].trail)
    assert trail == [(-250000.0, 500000.0), (-250000.0, 500002.0), (-250000.0, 500004.0)]


# --------------------------------------------------------------------------- #
# Weapons


def test_a_projectile_is_stored_as_a_weapon_and_not_as_a_track() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x30, T="0.5|1.25|3000", Type="Weapon+Missile", Color="Violet")))

    assert 0x30 in subject.weapons
    assert 0x30 not in subject.tracks
    weapon = subject.weapons[0x30]
    assert (weapon.kind, weapon.color) == ("Missile", "violet")
    assert "Projectile" in WEAPON_TYPE_MARKERS


def test_a_weapon_keeps_its_class_when_a_later_line_is_only_a_position() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x30, T="0.5|1.25|3000", Type="Projectile+Shell")))
    subject.apply(frame(2.0, ObjectUpdate(id=0x30, properties={"T": "0.6|1.3|2800"})))

    assert 0x30 not in subject.tracks
    assert subject.weapons[0x30].alt == pytest.approx(2800.0)
    assert subject.weapons[0x30].kind == "Shell"


def test_a_position_line_for_an_id_the_store_never_saw_is_ignored() -> None:
    subject = store(weapon_max=1, weapon_ttl=1000.0)
    subject.apply(frame(1.0, update(0x30, T="0.5|1.25|3000", Type="Projectile+Shell"),
                        update(0x31, T="0.5|1.25|3000", Type="Projectile+Shell")))
    assert 0x30 not in subject.weapons          # evicted by the cap, and still being updated

    subject.apply(frame(2.0, ObjectUpdate(id=0x30, properties={"T": "0.5|1.25|2950"})))

    assert 0x30 not in subject.weapons
    assert 0x30 not in subject.tracks


def test_a_weapon_disappears_when_its_ttl_is_past() -> None:
    subject = store(weapon_ttl=5.0)
    subject.apply(frame(1.0, update(0x30, T="0.5|1.25|3000", Type="Projectile+Shell")))
    subject.apply(frame(3.0, ObjectUpdate(id=0x30, properties={"T": "0.6|1.26|2900"})))

    assert subject.apply(frame(7.9, update(0x10, T=FULL))).gone == []
    delta = subject.apply(frame(8.1, update(0x10, T=FULL)))

    assert 0x30 not in subject.weapons
    assert delta.gone == [0x30]


def test_the_weapon_cap_evicts_the_oldest_first() -> None:
    subject = store(weapon_max=2)
    subject.apply(frame(1.0, update(0x30, T="0.5|1.25|3000", Type="Projectile+Shell"),
                        update(0x31, T="0.5|1.25|3000", Type="Projectile+Shell")))
    delta = subject.apply(frame(1.1, update(0x32, T="0.5|1.25|3000", Type="Projectile+Shell")))

    assert sorted(subject.weapons) == [0x31, 0x32]
    assert delta.gone == [0x30]


# --------------------------------------------------------------------------- #
# Epochs


def test_an_offset_regression_starts_a_new_epoch_and_clears_the_store() -> None:
    subject = store()
    subject.apply(frame(100.0, update(0x10, T=FULL)))
    subject.apply(frame(101.0, update(0x30, T="0.5|1.25|3000", Type="Projectile+Shell")))
    before = subject.epoch

    delta = subject.apply(frame(0.5, update(0x20, T=FULL)))

    assert subject.epoch == before + 1
    assert delta.reset is True
    assert sorted(subject.tracks) == [0x20]
    assert subject.weapons == {}


def test_a_new_preamble_moves_the_reference_and_starts_a_new_epoch() -> None:
    subject = TrackStore(header(objects=[update(0x10, T=FULL, Color="Blue")]))
    assert subject.tracks[0x10].color == "blue"
    first_epoch = subject.epoch

    subject.load(header(reference_lat=40.0, reference_lon=33.0,
                        objects=[update(0x20, T="1.0|2.0|5000")]))

    assert subject.epoch == first_epoch + 1
    assert subject.reference == (40.0, 33.0)
    assert sorted(subject.tracks) == [0x20]
    assert (subject.tracks[0x20].lat, subject.tracks[0x20].lon) == pytest.approx((42.0, 34.0))


def test_airbases_survive_until_the_next_mission() -> None:
    subject = store()
    subject.set_airbases([{"name": "Batumi", "x": -355000.0, "z": 617000.0}])
    subject.apply(frame(1.0, update(0x10, T=FULL)))
    assert subject.airbases[0]["name"] == "Batumi"

    subject.apply(frame(0.1, update(0x20, T=FULL)))

    assert subject.airbases == []


# --------------------------------------------------------------------------- #
# The stall report

#: A ship's nine-field line, as the export sends it, and the three-field line a paused export
#: repeats for it (lon|lat|alt, no world metres).
SHIP = "1.3609873|6.2376412||||271.7|89017.39|-97136.6|270"
SHIP_PAUSED = "1.3609873|6.2376412|"
#: An aircraft's nine-field line, moving east with ``u``.
AIR = "0.5|1.25|3000|0|0|90|{u}|-250000|90"


def test_a_paused_stream_never_reports_its_standing_tracks(caplog) -> None:
    """A paused mission keeps sending lines whose transforms do not change: no track moving
    anywhere is the mission standing still, not a layout read wrong."""
    caplog.set_level(logging.WARNING, logger="services.radar.tracks")
    subject = store()           # no projection: the paused three-field lines cannot move x/z
    subject.apply(frame(1.0, update(0x10, Type="Sea+Watercraft", T=SHIP)))
    for step in range(2, 42):
        subject.apply(frame(float(step), update(0x10, Type="Sea+Watercraft", T=SHIP_PAUSED)))

    assert "held its position" not in caplog.text


def test_a_held_track_is_reported_while_another_track_moves(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="services.radar.tracks")
    subject = store()
    subject.apply(frame(1.0, update(0x10, Type="Sea+Watercraft", T=SHIP)))
    for step in range(1, 40):
        subject.apply(frame(float(step),
                            update(0x10, Type="Sea+Watercraft", T=SHIP_PAUSED),
                            update(0x11, T=AIR.format(u=500000 + step * 5))))

    assert "radar track 16 " in caplog.text
    assert "field counts 3:" in caplog.text


def test_a_pause_does_not_count_towards_the_held_time(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="services.radar.tracks")
    subject = store()
    subject.apply(frame(1.0, update(0x10, Type="Sea+Watercraft", T=SHIP)))
    for step in range(2, 62):                                   # 60 s of a paused mission
        subject.apply(frame(float(step), update(0x10, Type="Sea+Watercraft", T=SHIP_PAUSED)))
    for step in range(62, 92):                                  # 30 s of running stream, ship held
        subject.apply(frame(float(step),
                            update(0x10, Type="Sea+Watercraft", T=SHIP_PAUSED),
                            update(0x11, T=AIR.format(u=500000 + step * 5))))
    assert "held its position" not in caplog.text

    subject.apply(frame(92.0,
                        update(0x10, Type="Sea+Watercraft", T=SHIP_PAUSED),
                        update(0x11, T=AIR.format(u=500000 + 92 * 5))))

    assert "radar track 16 " in caplog.text


# --------------------------------------------------------------------------- #
# The recording


@pytest.fixture(scope="module")
def recording():
    with open_acmi(FIXTURE) as stream:
        preamble = read_header(stream)
    return preamble, list(iter_frames(FIXTURE))


def test_the_preamble_globals_are_not_an_object_on_the_map(recording) -> None:
    preamble, _frames = recording
    subject = TrackStore(preamble)

    assert 0 not in subject.tracks
    assert 0 not in subject.weapons
    assert len(subject.tracks) == 54


def test_the_recorded_aircraft_sits_on_the_world_coordinates_its_first_frame_names(recording) -> None:
    preamble, _frames = recording
    subject = TrackStore(preamble)

    track = subject.tracks[0x903]

    # 903,T=9.4537947|5.4207346|4063.83|45.7|-2.9|88.9|746962.31|-137192.14|81.6 — the preamble holds
    # the state at the window start and the first frame's own lines beside it, merged id by id.
    assert (track.z, track.x) == pytest.approx((746962.31, -137192.14))
    assert track.alt == pytest.approx(4063.83)
    assert track.hdg == pytest.approx(81.6)
    assert (track.lat, track.lon) == pytest.approx((43.4207346, 43.4537947))


def test_the_recording_keeps_its_three_aircraft_and_loses_the_shells_it_deleted(recording) -> None:
    preamble, frames = recording
    subject = TrackStore(preamble, trail_seconds=1.0)
    gone: list[int] = []
    for one in frames:
        gone.extend(subject.apply(one).gone)

    aircraft = {object_id for object_id, track in subject.tracks.items()
                if track.category in ("air", "rotary")}
    assert aircraft == {0x903, 0x1A102, 0x1A202}, sorted(subject.tracks)
    assert subject.tracks[0x903].color == "blue"
    assert subject.tracks[0x903].side == "blue"
    assert subject.tracks[0x1A102].color == "red"
    assert len(gone) == 14
    assert all(object_id not in subject.weapons for object_id in gone)
    # 903,T=9.4808686|5.4387463|3504.81|-59.1|5.5|219.6|748901.12|-134911.64|212.3 — the last line the
    # recording holds for it, thirty seconds and 140 frames after the preamble sample
    assert (subject.tracks[0x903].z, subject.tracks[0x903].x) == pytest.approx((748901.12, -134911.64))
    assert subject.tracks[0x903].alt == pytest.approx(3504.81)
    assert subject.tracks[0x903].hdg == pytest.approx(212.3)


# --------------------------------------------------------------------------- #
# What is drawn, and which way


def test_a_track_is_drawn_by_its_class_not_its_model_name() -> None:
    """``kind`` is the LAST token of the type chain (the model), so every aircraft, ship and tank
    drew the same symbol: the drawing class is the chain's first token."""
    subject = store()
    subject.apply(frame(1.0,
                        update(0x10, Type="Air+FixedWing+Wingman+F-16C_50"),
                        update(0x11, Type="Air+Rotary+Attack+AH-64D"),
                        update(0x12, Type="Sea+Destroyer+Arleigh Burke IIa"),
                        update(0x13, Type="Ground+Vehicle+Armor+T-72B3")))

    assert subject.tracks[0x10].category == "air"
    assert subject.tracks[0x11].category == "rotary"
    assert subject.tracks[0x12].category == "ship"
    assert subject.tracks[0x13].category == "ground"


def test_a_track_that_reports_no_heading_flys_its_bearing() -> None:
    """The real-time export sends no ``HDG`` on a position line, so a symbol that only ever read one
    pointed north for the whole flight."""
    subject = store()
    subject.apply(frame(1.0, update(0x10, T="0.5|1.25|3000|0|0")))        # lon|lat|alt|U|V
    subject.apply(frame(2.0, update(0x10, T="0.5|1.25|3000|1000|0")))     # 1 km east

    assert subject.tracks[0x10].hdg == pytest.approx(90.0, abs=1.0)
    assert subject.tracks[0x10].hdg_derived


def test_a_reported_heading_is_never_second_guessed() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T=FULL)))                # 9 fields, heading 90
    subject.apply(frame(2.0, update(0x10, T="0.5|1.25|3000|1000|0")))

    assert subject.tracks[0x10].hdg == pytest.approx(90.0)
    assert not subject.tracks[0x10].hdg_derived


def test_a_moving_track_carries_its_measured_speed() -> None:
    """The export sends no speed either, so the card showed nothing: 250 m/s is 486 kt."""
    subject = store()
    subject.apply(frame(1.0, update(0x10, T="0.5|1.25|3000|0|0")))
    subject.apply(frame(2.0, update(0x10, T="0.5|1.25|3000|250|0")))

    assert subject.tracks[0x10].spd == pytest.approx(486, rel=0.05)


def test_a_fighter_is_never_reported_faster_than_it_can_fly() -> None:
    """A sample that moved further in one frame than the frame's offset accounts for printed
    2,994 kt on a 500 kt aircraft; the class ceiling is the guard that cannot be argued with."""
    subject = store()
    subject.apply(frame(1.0, update(0x10, T="0.5|1.25|3000|0|0")))
    subject.apply(frame(1.2, update(0x10, T="0.5|1.25|3000|2000|0")))   # 2 km in 0.2 s

    assert subject.tracks[0x10].spd <= 1600


def test_climbing_and_descending_are_measured() -> None:
    subject = store()
    subject.apply(frame(1.0, update(0x10, T="0.5|1.25|3000|0|0")))
    subject.apply(frame(2.0, update(0x10, T="0.5|1.25|3000|0|0")))       # level
    subject.apply(frame(3.0, update(0x10, T="0.5|1.25|3050|0|0")))       # +50 m in one second

    # measured over the two seconds the window spans, not the last frame alone: 25 m/s = 4,900 fpm
    assert subject.tracks[0x10].vs == pytest.approx(4900, abs=100)


def test_a_shortened_type_chain_does_not_replace_the_model() -> None:
    """An export can follow the full chain with a bare "Air+FixedWing": the label then printed
    FixedWing under every fighter, which the shape already says."""
    subject = store()
    subject.apply(frame(1.0, update(0x10, Type="Air+FixedWing+Wingman+F-15C")))
    subject.apply(frame(2.0, update(0x10, Type="Air+FixedWing")))

    assert subject.tracks[0x10].kind == "F-15C"


def test_a_chain_with_no_model_names_no_model() -> None:
    from services.radar.tracks import model_of

    assert model_of("Air+FixedWing") == ""
    assert model_of("Ground+Vehicle+Armor") == "Armor"
