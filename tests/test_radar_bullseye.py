"""The mission's bullseye, read from the .miz the server is running."""

import os
import zipfile
from pathlib import Path

from services.radar.bullseye import bullseyes_of, read_bullseyes

MISSION = '''mission =
{
    ["triggers"] = {},
    ["coalition"] =
    {
        ["blue"] =
        {
            ["bullseye"] =
            {
                ["y"] = 617414,
                ["x"] = -291014,
            }, -- end of ["bullseye"]
            ["nav_points"] = {},
            ["name"] = "blue",
        }, -- end of ["blue"]
        ["red"] =
        {
            ["bullseye"] =
            {
                ["y"] = 729000,
                ["x"] = 140500,
            }, -- end of ["bullseye"]
            ["name"] = "red",
        }, -- end of ["red"]
    }, -- end of ["coalition"]
}
'''


#: The same table as DCS dumps it with plain identifiers instead of quoted keys, which is the shape
#: a mission saved by the newer exporter carries.
BARE = """mission =
{
    coalition =
    {
        blue =
        {
            bullseye =
            {
                y = 123330.21538246,
                x = 125550.81181196,
            },
            name = "blue",
        },
        neutrals =
        {
            bullseye =
            {
                y = 0,
                x = 0,
            },
            name = "neutrals",
        },
        red =
        {
            bullseye =
            {
                y = 123195.5,
                x = 125649.25,
            },
            name = "red",
        },
    },
}
"""

#: And the single-quoted spelling, which some third-party exporters emit.
SINGLE_QUOTED = """mission =
{
    ['coalition'] = { ['blue'] = { ['nav_points'] = {}, ['name'] = 'blue',
        ['bullseye'] = { ['y'] = -239177.46463468, ['x'] = 11156.490570742 } } }
}
"""


def _miz(tmp_path: Path, mission: str, name: str = "m.miz") -> Path:
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mission", mission)
    return path


def test_both_coalitions_are_read_with_the_mission_axes(tmp_path):
    """The map draws in metres, so ``y`` arrives as ``z``: a bullseye placed on swapped axes is
    hundreds of kilometres from where the mission put it."""
    points = read_bullseyes(_miz(tmp_path, MISSION))
    assert points == {"blue": {"x": -291014.0, "z": 617414.0},
                      "red": {"x": 140500.0, "z": 729000.0}}


def test_a_mission_with_one_bullseye_reads_only_that_one(tmp_path):
    """A coalition that defines none is absent, not a zero point at the map origin."""
    mission = MISSION.split('["red"] =')[0]
    assert read_bullseyes(_miz(tmp_path, mission)) == {"blue": {"x": -291014.0, "z": 617414.0}}


def test_the_key_spelling_does_not_decide_whether_a_bullseye_is_found(tmp_path):
    """DCS dumps the coalition table with quoted keys, with bare identifiers, and with single
    quotes — all three are the same table, and a read that only knows one of them reports "no
    bullseye" for missions that plainly have one."""
    bare = read_bullseyes(_miz(tmp_path, BARE, "bare.miz"))
    assert bare["blue"] == {"x": 125550.81181196, "z": 123330.21538246}
    assert bare["red"] == {"x": 125649.25, "z": 123195.5}
    single = read_bullseyes(_miz(tmp_path, SINGLE_QUOTED, "sq.miz"))
    assert single == {"blue": {"x": 11156.490570742, "z": -239177.46463468}}


def test_a_bullseye_left_at_the_origin_is_no_bullseye(tmp_path):
    """An unset bullseye is written as 0,0, and drawing a ring at the map origin is worse than
    drawing none: the pair is the default, not a point anybody chose."""
    assert read_bullseyes(_miz(tmp_path, BARE.replace("y = 123330.21538246",
                                                       "y = 0").replace(
        "x = 125550.81181196", "x = 0"))) == {"red": {"x": 125649.25, "z": 123195.5}}


def test_a_country_list_named_coalitions_is_not_the_coalition_table(tmp_path):
    """The same mission carries a top-level ``coalitions = { blue = { 21, 11, ... } }`` of country
    ids; reading forward from it finds a list of numbers where the bullseye should be."""
    body = ('mission = { coalitions = { blue = { 21, 11, 8 }, red = { 18, 24 } }, '
            'coalition = { blue = { bullseye = { y = 617414, x = -291014 } } } }')
    assert read_bullseyes(_miz(tmp_path, body)) == {"blue": {"x": -291014.0, "z": 617414.0}}


def test_a_mission_without_a_coalition_block_has_no_bullseyes(tmp_path):
    assert read_bullseyes(_miz(tmp_path, 'mission = { ["triggers"] = {} }')) == {}


def test_a_unit_named_blue_is_not_read_as_the_coalition_block(tmp_path):
    """``["blue"]`` also names groups and countries; only the one carrying a bullseye counts."""
    body = 'mission = { ["coalition"] = { ["blue"] = { ["name"] = "blue" } } }'
    assert read_bullseyes(_miz(tmp_path, body)) == {}


def test_a_file_that_is_not_a_zip_is_not_an_error(tmp_path):
    path = tmp_path / "broken.miz"
    path.write_bytes(b"not a zip at all")
    assert read_bullseyes(path) == {}


def test_nothing_named_is_nothing_read():
    assert read_bullseyes(None) == {} and read_bullseyes("") == {}


def test_the_same_mission_is_read_once_and_a_new_one_is_read_again(tmp_path):
    """The page renders on every request; the file is read when it changes, not when it is asked."""
    path = _miz(tmp_path, MISSION)
    first = bullseyes_of(path)
    assert first["blue"]["z"] == 617414.0
    moved = MISSION.replace('["y"] = 617414', '["y"] = 600000')
    _miz(tmp_path, moved)
    # a same-tick rewrite can land on the same modification time, which is the cache key
    later = int(path.stat().st_mtime) + 10
    os.utime(path, (later, later))
    second = bullseyes_of(path)
    assert second["blue"]["z"] == 600000.0
