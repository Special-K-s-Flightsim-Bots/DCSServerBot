"""The ACMI reader, indexer and trimmer in ``core.tacview.acmi``.

The fixtures are written the way a DCS export writes them: a byte-order mark, CRLF line endings,
the global properties spread over several ``0,…`` lines, and object ids in hexadecimal.
"""
from __future__ import annotations

import gzip
import io
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from core.tacview import (
    HUMAN_SLOT_RE,
    collect_tracks,
    frame_from_lines,
    is_aircraft,
    is_human_slot,
    iter_frames,
    iter_raw_frames,
    open_acmi,
    parse_object_line,
    read_header,
    scan,
    trim,
    trim_stream,
)

#: 1 and 6 are player aircraft, 2 a helicopter, 7 joins later. 3 is a building, 4 a weapon, and 5
#: is an AI-occupied player slot (``Player#001-02`` inside group ``Player``).
BODY = """\
#0
1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot01,Group=Red
2,Type=Air+Rotorcraft,Name=Mi-8MT,Pilot=Pilot02,Group=Blue
3,Type=Ground+Structure,Name=Building
4,Type=Weapon+Missile,Name=AIM-120
5,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Player#001-02,Group=Player
6,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Player#001-03,Group=Aerial-1
#30
1,T=1|2|3|4|5|6
7,Type=Air+FixedWing,Name=F-16C_50,Pilot=Pilot07,Group=Green
#60
-2
#90
7,T=7|8|9|10|11|12
#120
1,T=13|14|15|16|17|18
"""

PREAMBLE = """\
FileType=text/acmi/tacview
FileVersion=2.2
0,ReferenceTime=2026-12-01T19:00:00Z
0,RecordingTime=2026-12-01T19:00:05Z
0,Title=Through the Inferno\\, Evasive
0,Briefing=First line\\
Second line
0,DataSource=DCS
0,DataRecorder=DCS
"""


def write_acmi(path, body: str = BODY, preamble: str = PREAMBLE, *, crlf: bool = True,
               bom: bool = True) -> str:
    text = preamble + body
    if crlf:
        text = text.replace("\n", "\r\n")
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return str(path)


@pytest.fixture
def acmi(tmp_path):
    return write_acmi(tmp_path / "recording.acmi")


def test_reads_a_dcs_shaped_header(acmi):
    with open_acmi(acmi) as stream:
        header = read_header(stream)
    assert header.file_type == "text/acmi/tacview"
    assert header.file_version == "2.2"
    assert header.reference_time == datetime(2026, 12, 1, 19, 0, 0)
    # the escaped comma arrives unescaped, and the continuation keeps its newline
    assert header.properties["Title"] == "Through the Inferno, Evasive"
    assert header.properties["Briefing"] == "First line\nSecond line"
    # the globals were spread over several lines and merged into object 0
    assert header.objects[0].id == 0
    assert header.objects[0].properties["DataRecorder"] == "DCS"


def test_frames_merge_repeated_ids_of_one_offset():
    frame = frame_from_lines(12.0, ["1,T=1|2|3", "1,Name=Renamed", "-4", "4,T=9|9|9"])
    assert [update.id for update in frame.updates] == [1, 4]
    merged = frame.updates[0]
    assert merged.properties == {"T": "1|2|3", "Name": "Renamed"}
    assert merged.deleted is False


def test_parse_object_line_handles_hex_ids_and_escapes():
    update = parse_object_line("3000102,T=41.6|41.5|2000,Name=C172\\, Trainer")
    assert update.id == 0x3000102
    assert update.properties["Name"] == "C172, Trainer"


def test_comments_and_blank_lines_are_ignored(acmi):
    text = open(acmi, encoding="utf-8-sig").read()
    text = text.replace("#30", "// a comment\n\n#30")
    path = acmi.replace("recording", "commented")
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    assert [frame.offset for frame in iter_frames(path)] == [0.0, 30.0, 60.0, 90.0, 120.0]


def test_raw_frames_keep_their_object_lines(acmi):
    frames = list(iter_raw_frames(acmi))
    assert [frame.offset for frame in frames] == [0.0, 30.0, 60.0, 90.0, 120.0]
    assert frames[2].lines == ["-2"]


def test_scan_indexes_aircraft_only(acmi):
    recording = scan(acmi)
    assert [track.id for track in recording.tracks] == [1, 2, 6, 7]
    assert recording.first_offset == 0.0
    assert recording.last_offset == 120.0
    assert recording.duration == 120.0
    six = next(track for track in recording.tracks if track.id == 6)
    assert (six.pilot, six.group, six.name) == ("Player#001-03", "Aerial-1", "FA-18C_hornet")


def test_scan_closes_deleted_and_open_tracks(acmi):
    tracks = {track.id: track for track in collect_tracks(acmi)}
    assert (tracks[1].created_offset, tracks[1].deleted_offset) == (0.0, 120.0)
    assert (tracks[2].created_offset, tracks[2].deleted_offset) == (0.0, 60.0)
    assert (tracks[7].created_offset, tracks[7].deleted_offset) == (30.0, 120.0)


def test_aircraft_and_human_slot_rules():
    assert is_aircraft("Air+FixedWing") is True
    assert is_aircraft("Air+Rotorcraft") is True
    assert is_aircraft("Air+FixedWing+Static") is True
    assert is_aircraft("Ground+Structure") is False
    assert is_aircraft("Weapon+Missile") is False
    assert HUMAN_SLOT_RE.search("Player#001-02") is not None
    assert is_human_slot("Player#001-02", "Player") is False
    assert is_human_slot("Player#001-03", "Aerial-1") is True
    assert is_human_slot("Pilot01", "Red") is True


def test_zip_and_gzip_wrapped_recordings(tmp_path):
    text = (PREAMBLE + BODY).replace("\n", "\r\n").encode("utf-8")
    zipped = tmp_path / "recording.zip.acmi"
    with zipfile.ZipFile(zipped, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("recording.txt.acmi", text)
    packed = tmp_path / "recording.gz.acmi"
    packed.write_bytes(gzip.compress(text))
    for path in (zipped, packed):
        recording = scan(path)
        assert recording.header.file_version == "2.2"
        assert [track.id for track in recording.tracks] == [1, 2, 6, 7]


def test_a_zip_whose_directory_was_never_written_still_reads(tmp_path):
    """An export that is still being written has no directory at the end of the file yet, and an
    interrupted one never gets it. The frames are on disk, so the local header is enough to read them.
    """
    text = (PREAMBLE + BODY).replace("\n", "\r\n").encode("utf-8")
    for method, label in ((zipfile.ZIP_DEFLATED, "deflate"), (zipfile.ZIP_STORED, "stored")):
        intact = tmp_path / f"{label}.zip.acmi"
        with zipfile.ZipFile(intact, "w", method) as archive:
            archive.writestr("Tacview-test.txt.acmi", text)
        expected = [track.id for track in scan(intact).tracks]

        cut = tmp_path / f"{label}-open.zip.acmi"
        cut.write_bytes(intact.read_bytes()[:-22])      # the end-of-central-directory record

        assert [track.id for track in scan(cut).tracks] == expected
        assert expected == [1, 2, 6, 7]


def test_a_damaged_archive_names_the_damage_without_a_bad_zip_file_error(tmp_path):
    """A file that starts like a zip and holds no readable header must say so, and not leak the
    library's own wording into the index log."""
    path = tmp_path / "damaged.zip.acmi"
    path.write_bytes(b"PK\x03\x04" + b"\x00" * 12)
    with pytest.raises(ValueError) as caught:
        scan(path)
    assert "damaged" in str(caught.value)
    assert "not a zip file" not in str(caught.value)


def test_a_file_that_stops_mid_property_indexes_what_arrived(tmp_path):
    """DCS writes the plain ``.acmi`` as it flies, so the last line can end inside a property: the
    properties before the cut are real, and the file is not the index's problem until it is finished."""
    text = (PREAMBLE + BODY).replace("\n", "\r\n") + "#5\r\n"
    path = tmp_path / "in-progress.txt.acmi"
    path.write_bytes((text + "4d02,T=5.9547925|4.2653084|7618.46,AG").encode("utf-8"))

    recording = scan(path)
    assert [track.id for track in recording.tracks] == [1, 2, 6, 7]


def test_a_line_cut_down_to_its_object_id_is_dropped_entirely(tmp_path):
    """``103,AG`` holds no complete property: the line carries nothing and must not become a track."""
    text = (PREAMBLE + BODY).replace("\n", "\r\n") + "#5\r\n"
    path = tmp_path / "cut-at-the-id.txt.acmi"
    path.write_bytes((text + "103,AG").encode("utf-8"))

    assert [track.id for track in scan(path).tracks] == [1, 2, 6, 7]


def test_a_deletion_on_the_unterminated_last_line_is_kept(tmp_path):
    """``-<id>`` is a complete line without a property: the missing newline does not make it partial."""
    text = (PREAMBLE + BODY).replace("\n", "\r\n") + "#120\r\n"
    path = tmp_path / "ends-with-a-deletion.acmi"
    path.write_bytes((text + "-4d02").encode("utf-8"))

    recording = scan(path)
    assert [track.id for track in recording.tracks] == [1, 2, 6, 7]
    assert recording.last_offset == 120.0


def test_a_malformed_property_before_the_last_line_is_still_an_error(tmp_path):
    """Tolerance is for the unfinished tail only: a terminated bad line is corruption, and the file
    must be reported rather than half-indexed."""
    text = (PREAMBLE + BODY).replace("\n", "\r\n") + "#5\r\n"
    path = tmp_path / "corrupt.acmi"
    path.write_bytes((text + "4d02,T=1|2|3,AG\r\n").encode("utf-8"))

    with pytest.raises(ValueError):
        scan(path)


def test_trim_rebases_offsets_and_advances_the_clock(tmp_path, acmi):
    out = tmp_path / "trim.acmi"
    trim(acmi, out, 60, 90)
    text = out.read_text(encoding="utf-8-sig")
    assert text.splitlines()[0:2] == ["FileType=text/acmi/tacview", "FileVersion=2.2"]
    # the reference time moves with the window so the flight keeps its absolute clock
    assert "ReferenceTime=2026-12-01T19:01:00Z" in text
    # the frame at the window start becomes the initial time frame: no "#0" line is written
    assert not any(line.startswith("#0") for line in text.splitlines())
    assert [frame.offset for frame in iter_frames(out)] == [30.0]


def test_trim_declares_the_state_objects_have_at_the_window_start(tmp_path, acmi):
    out = tmp_path / "trim.acmi"
    trim(acmi, out, 60, 90)
    with open_acmi(out) as stream:
        header = read_header(stream)
    declared = {update.id: update.properties for update in header.objects}
    # object 1 moved at 30, before the window: the trimmed file must carry that position
    assert declared[1]["T"] == "1|2|3|4|5|6"
    # object 7 joined at 30 and is alive at the window start
    assert declared[7]["Pilot"] == "Pilot07"
    # the helicopter is still declared: its deletion happens at the window's first frame
    assert 2 in declared


def test_trim_output_re_indexes_to_the_same_flight(tmp_path, acmi):
    out = tmp_path / "trim.acmi"
    trim(acmi, out, 60, 90)
    tracks = {track.id: (track.created_offset, track.deleted_offset)
              for track in collect_tracks(out)}
    # the window ends at 30: the next frame is at 120, past the requested end
    assert tracks == {1: (0.0, 30.0), 6: (0.0, 30.0), 7: (0.0, 30.0)}


def test_trim_can_run_to_the_end_of_the_file(tmp_path, acmi):
    out = tmp_path / "tail.acmi"
    trim(acmi, out, 30)
    assert [frame.offset for frame in iter_frames(out)] == [30.0, 60.0, 90.0]
    assert {track.id for track in collect_tracks(out)} == {1, 2, 6, 7}


def test_trim_start_past_the_last_frame_raises(tmp_path, acmi):
    with pytest.raises(ValueError, match="past the last frame"):
        trim(acmi, tmp_path / "empty.acmi", 600)


# --------------------------------------------------------------------------- trimming a stream


def _stream(chunks, start: float, end: float | None = None) -> bytes:
    """The bytes ``trim_stream`` writes for one chunked source and one window."""
    pieces: list[str] = []
    trim_stream(chunks, pieces.append, start, end)
    return "".join(pieces).encode("utf-8")


def test_trim_stream_over_chunks_is_byte_identical_to_trim(tmp_path, acmi):
    """Every chunk size — down to one byte, so boundaries fall inside lines and continuations —
    must produce exactly the file ``trim`` writes for the same window."""
    expected = tmp_path / "trim.acmi"
    trim(acmi, expected, 60, 90)
    wanted = expected.read_bytes()
    data = Path(acmi).read_bytes()
    for size in (1, 2, 3, 7, 64, 1000, len(data)):
        chunks = (data[index:index + size] for index in range(0, len(data), size))
        assert _stream(chunks, 60, 90) == wanted, f"a {size}-byte chunk feed diverged"


def _packed(tmp_path, data: bytes, *, method: int = zipfile.ZIP_DEFLATED,
            cut: int = 0) -> bytes:
    """A zip archive holding *data* as its ACMI member, optionally without its directory."""
    archive = tmp_path / "packed.zip.acmi"
    with zipfile.ZipFile(archive, "w", method) as zipped:
        zipped.writestr("recording.acmi", data)
    raw = archive.read_bytes()
    return raw[:len(raw) - cut] if cut else raw


@pytest.mark.parametrize("method", [zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED],
                         ids=["deflated", "stored"])
@pytest.mark.parametrize("cut", [0, 22], ids=["with-directory", "directory-cut"])
def test_trim_stream_reads_a_zip_acmi_through_its_local_header(tmp_path, acmi, method, cut):
    """A ``.zip.acmi`` is what DCS writes with compression on: the window is cut from the member's
    text, never from the archive's bytes. A directory-cut archive is an export still being written,
    and it must trim exactly the same — every prefix of it is already on disk."""
    packed = _packed(tmp_path, Path(acmi).read_bytes(), method=method, cut=cut)
    expected = tmp_path / "trim.acmi"
    trim(acmi, expected, 60, 90)
    wanted = expected.read_bytes()
    for size in (1, 3, 7, 64, 1000, len(packed)):
        chunks = (packed[index:index + size] for index in range(0, len(packed), size))
        assert _stream(chunks, 60, 90) == wanted, f"a {size}-byte chunk feed diverged"


def test_trim_stream_reads_a_gzip_acmi(tmp_path, acmi):
    expected = tmp_path / "trim.acmi"
    trim(acmi, expected, 30)
    packed = gzip.compress(Path(acmi).read_bytes())
    assert _stream([packed], 30) == expected.read_bytes()


def test_trim_stream_reads_a_zip_written_with_a_data_descriptor(tmp_path, acmi):
    """An archive written to a non-seekable stream leaves the member's size out of its local header
    (flag 0x8, sizes in a trailing descriptor). The member then ends where its compressed data ends,
    which the inflater itself tells us."""
    class Unseekable(io.BytesIO):
        def seekable(self) -> bool:
            return False

        def seek(self, *args: Any, **kwargs: Any) -> int:
            raise io.UnsupportedOperation("seek")

    buffer = Unseekable()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("recording.acmi", Path(acmi).read_bytes())
    packed = buffer.getvalue()
    assert packed[6] & 0x08, "the fixture did not write a data descriptor"
    expected = tmp_path / "trim.acmi"
    trim(acmi, expected, 60, 90)
    assert _stream([packed], 60, 90) == expected.read_bytes()


def test_trim_stream_accepts_text_chunks_and_splits_characters(tmp_path):
    """Text chunks are taken as they come, and a multi-byte character split across two chunks
    decodes to the same text a file read hands over."""
    path = write_acmi(tmp_path / "utf8.acmi", BODY.replace("Pilot02", "Pilot-Ü"))
    expected = tmp_path / "trim.acmi"
    trim(path, expected, 30)
    data = Path(path).read_bytes()
    assert _stream((data[index:index + 1] for index in range(len(data))), 30) == \
        expected.read_bytes()
    text = data.decode("utf-8")
    assert _stream(iter(text), 30) == expected.read_bytes()


def test_trim_stream_can_run_to_the_end_and_declares_the_state_at_the_window(acmi):
    path = Path(acmi).parent / "streamed.acmi"
    path.write_bytes(_stream([Path(acmi).read_bytes()], 30))
    assert [frame.offset for frame in iter_frames(path)] == [30.0, 60.0, 90.0]
    assert {track.id for track in collect_tracks(path)} == {1, 2, 6, 7}


def test_trim_stream_refuses_a_start_past_the_last_frame(acmi):
    with pytest.raises(ValueError, match="past the last frame"):
        _stream([Path(acmi).read_bytes()], 600)


def test_a_file_without_reference_time_is_refused(tmp_path):
    path = write_acmi(tmp_path / "broken.acmi", "#0\n1,Type=Air+FixedWing,Pilot=X,Group=Y\n",
                      "FileType=text/acmi/tacview\nFileVersion=2.2\n")
    with pytest.raises(ValueError, match="ReferenceTime"):
        scan(path)
