"""Pins for the generated RestAPI documentation (``plugins/restapi/generate_docs.py``).

Every assertion here is a property of the ROUTE TABLE the two mounts produce, never of a hand-written
list of names: a surface that stops mounting, a row that states no tag (and so falls back to its
plugin's name), a group that arrives in dict order, or a README table that drifts while the document
changes — each one reds here instead of shipping.

The generator is never pointed at the repository from this file: it renders into a temp directory and
the tree's own files are only READ for comparison.
"""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.action_surface import endpoint_rows
from plugins.restapi import generate_docs as generate
from plugins.restapi.api_v1 import PREFIX
from plugins.restapi.generate_docs import RouteDoc

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "restapi"

#: The tag vocabulary the two surfaces share — the closed set a v1 row may state.
V1_GROUPS = ("Info", "Servers", "Nodes", "Mission", "Airbase", "Statistics", "Replays", "Logs",
            "Utilities")

#: The groups only the deprecated surface uses, in the order the document prints them.
LEGACY_ONLY_GROUPS = ("Credits", "Instance Control", "Node Control", "Mission Control")

#: The ``##`` headings that are structure rather than a group.
STRUCTURE_HEADINGS = ("Table of Contents", "Machine API v1", "Summary Overview",
                      "Schema Models Reference")

_GROUP_SECTION = re.compile(r"^## (?P<name>.+)$", re.MULTILINE)
_V1_COUNTS = re.compile(r"serves (?P<total>\d+) routes — (?P<declared>\d+) declared endpoint rows "
                        r"and (?P<written>\d+) hand-written")


@pytest.fixture(scope="module")
def built() -> SimpleNamespace:
    """The application both surfaces are mounted on, and the rows read back off it."""
    app, _plugin, registered = generate.build_app()
    return SimpleNamespace(
        app=app,
        registered=registered,
        declared=generate.declared_paths(registered),
        rows=generate.collect_routes(app),
    )


@pytest.fixture(scope="module")
def api_text(built) -> str:
    return generate.render_api_doc(built.rows, built.app, built.declared)


@pytest.fixture(scope="module")
def readme_text(built) -> str:
    source = generate.README.read_text(encoding="utf-8")
    return generate.render_readme(source, built.rows, built.declared)


def _v1_rows(rows) -> list:
    return [row for row in rows if row.surface == generate.SURFACE_V1]


def _legacy_table(text: str) -> list[str]:
    """The table block of the README's ``## RestAPI`` section, line for line."""
    lines = text.splitlines()
    start = lines.index("## RestAPI")
    table = next((index for index in range(start, len(lines))
                  if lines[index].startswith("| API |")), -1)
    assert table >= 0, "the RestAPI section carries no summary table"
    end = table
    while end < len(lines) and lines[end].startswith("|"):
        end += 1
    return lines[table:end]


def _section(text: str, heading: str) -> str:
    """The body of the ``## <heading>`` section, without its own heading line."""
    start = text.index(f"## {heading}\n")
    start += len(f"## {heading}\n")
    rest = text[start:]
    end = rest.find("\n## ")
    return rest if end < 0 else rest[:end]


# ── both surfaces are mounted and documented ────────────────────────────────


def test_the_document_covers_both_surfaces(built):
    surfaces = {row.surface for row in built.rows}
    assert surfaces == {generate.SURFACE_V1, generate.SURFACE_LEGACY}


def test_every_mounted_route_is_printed_with_its_verb(built, api_text):
    """Each route the mounts install appears as its own ``###`` heading, verb included."""
    assert built.rows, "the mounts installed no route at all"
    for row in built.rows:
        assert f"### `{row.method}` `{row.path}`" in api_text, row


def test_the_summary_table_carries_a_surface_column(api_text):
    lines = api_text.splitlines()
    assert any(line.startswith("| API | Method | Surface |") for line in lines)
    header = next(index for index, line in enumerate(lines)
                  if line.startswith("| API | Method | Surface |"))
    summary = []
    for line in lines[header + 2:]:
        if not line.startswith("| "):
            break
        summary.append(line)
    assert summary
    assert all(line.split("|")[3].strip() in (generate.SURFACE_V1, generate.SURFACE_LEGACY)
               for line in summary)


def test_the_three_hand_written_v1_routes_are_documented(built):
    """The routes that are not rows — a file, an image, a multipart body — must not drop out."""
    written = {(row.method, row.path) for row in _v1_rows(built.rows)
               if (row.method, row.path) not in built.declared}
    assert written == {
        ("GET", f"{PREFIX}/players/{{ucid}}/traps/{{trap_id}}/image"),
        ("GET", f"{PREFIX}/replays/{{recording_id}}/download"),
        ("POST", f"{PREFIX}/servers/{{server_name}}/missions"),
    }


# ── the tags are authored ───────────────────────────────────────────────────


def test_every_v1_row_states_a_tag_of_the_closed_set(built):
    """No v1 row inherits its group: each one names a tag, and the document prints that tag."""
    registered = {(row.method, f"{PREFIX}{row.path}"): row for row in endpoint_rows()}
    checked = 0
    for row in _v1_rows(built.rows):
        declared = registered.get((row.method, row.path))
        if declared is None:      # a hand-written route, which is not a row
            continue
        checked += 1
        assert declared.tags, f"{declared.method} {declared.path} states no tag"
        assert declared.tags[0] == row.group
        assert row.group in V1_GROUPS, row
    assert checked, "no v1 row was checked"


def test_no_row_falls_back_to_its_plugin_name():
    """The regression: a row with no tag lands under its plugin's name — 28 of them under 'Mission'."""
    for row in endpoint_rows():
        if row.owner not in generate.DOCS_PLUGINS:
            continue
        assert row.tags, f"{row.owner}: {row.method} {row.path} states no tag"
        assert set(row.tags) <= set(generate.GROUP_ORDER), row


def test_the_document_carries_no_untagged_group(api_text):
    assert f"## {generate.UNTAGGED}" not in api_text
    assert "| Untagged |" not in api_text


# ── the group order ─────────────────────────────────────────────────────────


def test_the_groups_are_printed_in_the_fixed_order(api_text):
    headings = [match.group("name") for match in _GROUP_SECTION.finditer(api_text)]
    groups = [heading for heading in headings if heading not in STRUCTURE_HEADINGS]
    assert groups == list(V1_GROUPS) + list(LEGACY_ONLY_GROUPS)


def test_the_group_order_does_not_follow_the_route_table(built):
    """The order is the fixed list, not discovery order."""
    assert generate.group_order(built.rows) == list(V1_GROUPS) + list(LEGACY_ONLY_GROUPS)
    discovery_order = []
    for row in built.rows:
        if row.group not in discovery_order:
            discovery_order.append(row.group)
    assert discovery_order != generate.group_order(built.rows)


# ── the README ──────────────────────────────────────────────────────────────


def test_the_legacy_table_survives_a_regeneration(built, readme_text):
    """The deprecated table is byte-for-byte what it was: it is not this change's subject."""
    source = generate.README.read_text(encoding="utf-8")
    assert _legacy_table(readme_text) == _legacy_table(source)


def test_a_second_regeneration_prints_the_same_readme(built):
    source = generate.README.read_text(encoding="utf-8")
    once = generate.render_readme(source, built.rows, built.declared)
    twice = generate.render_readme(once, built.rows, built.declared)
    assert once == twice


def test_the_v1_section_carries_the_rows_and_the_count(built, readme_text):
    section = _section(readme_text, "RestAPI v1")
    counts = _V1_COUNTS.search(section)
    assert counts, section[:400]
    v1 = _v1_rows(built.rows)
    declared = [row for row in v1 if (row.method, row.path) in built.declared]
    assert int(counts.group("total")) == len(v1)
    assert int(counts.group("declared")) == len(declared)
    assert int(counts.group("written")) == len(v1) - len(declared)

    table = [line for line in section.splitlines()
             if line.startswith("| ") and not line.startswith(("| Group", "|---"))]
    assert len(table) == len(v1)
    assert section.count("[API.md](") == 1


def test_every_declared_v1_row_is_in_the_readme_table(built, readme_text):
    section = _section(readme_text, "RestAPI v1")
    for row in _v1_rows(built.rows):
        assert f"| {row.method} | {row.path} |" in section, row


# ── the files ───────────────────────────────────────────────────────────────


def test_the_generator_writes_into_the_directory_it_is_given(tmp_path):
    """The suite never touches the tree: the run is pointed at a temp directory."""
    before_api = generate.API_DOC.read_bytes()
    before_readme = generate.README.read_bytes()
    api_path, readme_path = generate.generate(tmp_path)
    assert api_path == tmp_path / "API.md"
    assert readme_path == tmp_path / "README.md"
    assert api_path.is_file() and readme_path.is_file()
    assert generate.API_DOC.read_bytes() == before_api
    assert generate.README.read_bytes() == before_readme


def test_the_document_in_the_tree_is_current(tmp_path):
    """A route, a tag or a summary that changes without a regeneration reds here."""
    api_path, readme_path = generate.generate(tmp_path)
    assert api_path.read_text(encoding="utf-8") == generate.API_DOC.read_text(encoding="utf-8")
    assert readme_path.read_text(encoding="utf-8") == generate.README.read_text(encoding="utf-8")


# ── the pipes in the cells ──────────────────────────────────────────────────


def _cells(line: str) -> list[str]:
    """The cells of a table line, split on UNESCAPED pipes only."""
    return line.replace("\\|", "\x00").split("|")


def _tables(text: str) -> list[tuple[int, list[str]]]:
    """``(header cell count, row lines)`` for every table block of *text*."""
    lines = text.splitlines()
    blocks, index = [], 0
    while index < len(lines):
        if not lines[index].startswith("|"):
            index += 1
            continue
        end = index
        while end < len(lines) and lines[end].startswith("|"):
            end += 1
        header = len(_cells(lines[index])) - 2      # the outer pipes carry two empty edges
        blocks.append((header, lines[index:end]))
        index = end
    return blocks


@pytest.mark.parametrize("document", ["api", "readme"])
def test_every_table_row_keeps_the_header_cell_count(api_text, readme_text, document):
    """A ``|`` inside a cell splits the row: every row must split into the header's cell count."""
    text = api_text if document == "api" else readme_text
    tables = _tables(text)
    assert tables, "the document carries no table at all"
    checked = 0
    split = []
    for header, block in tables:
        for line in block:
            checked += 1
            cells = len(_cells(line)) - 2
            if cells != header:
                split.append((header, cells, line[:120]))
    assert checked > 0
    assert not split, f"{len(split)} of {checked} table rows split wrongly: {split[:5]}"


def test_a_union_type_is_escaped_inside_the_cell(built, api_text):
    """The union reads as a type, not as extra columns, and its pipes are escaped."""
    union_rows = [row for row in built.rows if " | " in row.params_text()]
    assert union_rows, "no row carries a union type any more"
    for row in union_rows:
        shorthand = row.params_text().replace("|", "\\|")
        assert shorthand in api_text, row
    assert "\\|" in api_text


def test_a_pipe_in_a_description_does_not_split_the_row(built):
    """A description carrying a pipe is escaped by the same helper every table writer uses."""
    assert generate._cell("a | b") == "a \\| b"
    row = RouteDoc(method="GET", path="/x", surface=generate.SURFACE_LEGACY, group="Info",
                   summary="", description="one | two", params=(), media_type="", response="",
                   example="")
    line = generate._summary_table([row])[-1]
    assert "one \\| two |" in line
    assert len(_cells(line)) - 2 == 5


# ── the command line ────────────────────────────────────────────────────────


def test_output_and_no_readme_write_only_that_file(tmp_path):
    """``--output`` names the API file and ``--no-readme`` leaves the tree's README alone."""
    before_readme = generate.README.read_bytes()
    before_api = generate.API_DOC.read_bytes()
    target = tmp_path / "custom" / "api.md"
    assert generate.main(["--output", str(target), "--no-readme"]) == 0
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == generate.API_DOC.read_text(encoding="utf-8")
    assert generate.README.read_bytes() == before_readme
    assert generate.API_DOC.read_bytes() == before_api


def test_short_o_names_the_same_file(tmp_path):
    target = tmp_path / "short.md"
    assert generate.main(["-o", str(target), "--no-readme"]) == 0
    assert target.is_file()


def test_readme_writes_where_it_says(tmp_path):
    """``--readme`` targets the given file, seeded from the tree's README when it does not exist."""
    before_readme = generate.README.read_bytes()
    api_target = tmp_path / "api.md"
    readme_target = tmp_path / "docs" / "README.md"
    assert generate.main(["-o", str(api_target), "--readme", str(readme_target)]) == 0
    assert readme_target.is_file()
    assert "## RestAPI v1" in readme_target.read_text(encoding="utf-8")
    assert generate.README.read_bytes() == before_readme


def test_output_wins_over_the_directory(tmp_path):
    """``--out`` names a directory; ``--output`` overrides the API file inside it."""
    directory = tmp_path / "out"
    file_target = tmp_path / "elsewhere" / "api.md"
    assert generate.main(["--out", str(directory), "--output", str(file_target),
                          "--no-readme"]) == 0
    assert file_target.is_file()
    assert not (directory / "API.md").exists()


def test_the_plain_out_directory_still_takes_both_files(tmp_path):
    assert generate.main(["--out", str(tmp_path)]) == 0
    assert (tmp_path / "API.md").is_file() and (tmp_path / "README.md").is_file()
