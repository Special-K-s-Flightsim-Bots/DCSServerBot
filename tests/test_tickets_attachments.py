"""The attachment store: one validator, one writer, one reader — and every refusal it promises.

Pinned here against a REAL temporary directory (this module touches the filesystem and a database
neither), so each refusal is proved by what is NOT on disk after it:

* every refusal NAMES the file it refused: an empty name, an absolute path, a separator, ``..``, a
  NUL, a bidi/control character, a suffix outside the closed list, a declared length over the cap, a
  part larger than the cap and a batch over the per-ticket cap;
* the caps are THREE checks, not one: the DECLARED length is refused before a byte is read, a PART's
  own size is refused, and a chunked read is refused on its running total — and every one of them
  leaves no file behind;
* a stored name is a server-generated uuid4 hex plus the VALIDATED suffix: the client's name never
  reaches the disk, and the extension travels lower-cased;
* the write is EXCLUSIVE (``xb``): a colliding stored name raises and the file already there is
  never unlinked — the writer only ever removes what its own call created;
* a ticket folder that leaves the store (a symlink) is refused, because the parent's REAL path is
  what is compared with the root's;
* the download name is the ORIGINAL name through ``core.http_names`` — a quote or a CR in it can
  never become a header;
* a file that is already gone is a DEBUG line, never a failed close.

Every pin below fails while ``plugins/tickets/files.py`` does not exist.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from plugins.tickets import files

#: The shipped suffix list, spelled once here so a widened list reddens this module.
ACCEPTED = (".acmi", ".zip", ".png", ".jpg", ".jpeg", ".webp", ".txt", ".log")


def settings(**overrides) -> dict:
    """The store's settings for a config block that names *overrides* under ``attachments``."""
    return files.settings({"attachments": dict(overrides)} if overrides else {})


def root_of(tmp_path: Path, **overrides) -> Path:
    """The store's root for a config block, as ``plugins.tickets.actions`` resolves it."""
    overrides.setdefault("dir", str(tmp_path / "attachments"))
    return files.root({"attachments": dict(overrides)})


def upload(name: str, data: bytes = b"payload", **kwargs) -> files.Upload:
    """One incoming file as a surface hands it over."""
    return files.Upload(filename=name, data=data, **kwargs)


async def stored(tmp_path: Path, name: str, data: bytes = b"payload", ticket_id: int = 7,
                 **overrides) -> files.Stored:
    """Store one file into a fresh store and answer what the writer reports."""
    block = settings(**overrides)
    return await files.store(ticket_id, upload(name, data), root=root_of(tmp_path, **overrides),
                             max_file_mb=block["max_file_mb"])


# ---------------------------------------------------------------- the refusals, one pin each

def test_an_empty_name_is_refused():
    with pytest.raises(files.FileRefused) as refused:
        files.validate_name("")
    assert str(refused.value) == files.NO_NAME


def test_a_whitespace_only_name_is_refused_too():
    """A name of spaces is an empty name wearing a coat: the strip happens before the check."""
    with pytest.raises(files.FileRefused) as refused:
        files.validate_name("   ")
    assert str(refused.value) == files.NO_NAME


@pytest.mark.parametrize("name", [
    "/etc/passwd",
    "/tmp/acmi.txt",
    "C:\\Windows\\win.ini",
    "C:acmi.txt",
    "\\\\server\\share\\log.txt",
    "sub/inside.zip",
    "sub\\inside.zip",
    "..",
    "../escape.txt",
    "sub/../../escape.txt",
    "acmi..txt",
])
def test_a_name_that_is_a_path_is_refused(name):
    """Absolute, drive-qualified, separated or dot-dot: all refused, all naming the input."""
    with pytest.raises(files.FileRefused) as refused:
        files.validate_name(name)
    assert str(refused.value) == files.NAME_IS_A_PATH.format(name)


@pytest.mark.parametrize("name", [
    "acmi\x00.txt",
    "acmi\u202egnp.exe",                      # RIGHT-TO-LEFT OVERRIDE
    "acmi\u202d.txt",                         # LEFT-TO-RIGHT OVERRIDE
    "acmi\u2066.txt",                         # LEFT-TO-RIGHT ISOLATE
    "acmi\u200e.txt",                         # LEFT-TO-RIGHT MARK
    "ac\tmi.txt",
    "acmi\n.txt",
    "acmi\x7f.txt",
])
def test_a_name_with_a_control_or_bidi_character_is_refused(name):
    """A NUL truncates the name in C, a bidi override makes it lie about its own extension."""
    with pytest.raises(files.FileRefused) as refused:
        files.validate_name(name)
    assert str(refused.value) == files.NAME_HAS_CONTROL.format(name)


@pytest.mark.parametrize("name", ["acmi.exe", "acmi.sh", "acmi", "acmi.PNG.EXE", ".zip.exe",
                                  "acmi.html", "acmi.svg", "acmi.pdf", "acmi.tar.gz"])
def test_a_suffix_outside_the_closed_list_is_refused(name):
    """A closed list, not a deny-list: everything not named in it is refused, naming the list."""
    with pytest.raises(files.FileRefused) as refused:
        files.validate_name(name)
    assert str(refused.value) == files.UNKNOWN_SUFFIX.format(name, files.SUFFIX_LIST)


def test_every_accepted_suffix_is_accepted_whatever_its_case():
    """The list is the allow-list; a client that shouts its extension is still admitted."""
    for suffix in ACCEPTED:
        assert files.validate_name(f"acmi{suffix}") == (f"acmi{suffix}", suffix)
        assert files.validate_name(f"acmi{suffix.upper()}") == (f"acmi{suffix.upper()}", suffix)


@pytest.mark.asyncio
async def test_a_declared_length_over_the_cap_is_refused_before_a_byte_is_read(tmp_path):
    """The declared length is the first gate: nothing is created for a file already known too big."""
    store_root = root_of(tmp_path)
    with pytest.raises(files.FileRefused) as refused:
        await files.store(7, upload("acmi.zip", b"tiny", declared_size=26 * 1024 * 1024),
                          root=store_root, max_file_mb=25)
    assert str(refused.value) == files.TOO_BIG.format("acmi.zip", 25)
    assert not (store_root / "7").exists(), "a refused file must not create the ticket's folder"


@pytest.mark.asyncio
async def test_a_part_larger_than_the_cap_is_refused_on_its_own_size(tmp_path):
    """A part that carries MORE than it declared is caught on the bytes it actually holds."""
    store_root = root_of(tmp_path)
    body = b"x" * (1024 * 1024 + 1)
    with pytest.raises(files.FileRefused) as refused:
        await files.store(7, upload("acmi.log", body), root=store_root, max_file_mb=1)
    assert str(refused.value) == files.TOO_BIG.format("acmi.log", 1)
    assert _names_on_disk(store_root, 7) == [], "a refused part must leave no file"


@pytest.mark.asyncio
async def test_a_26_mb_part_is_refused_by_the_shipped_cap(tmp_path):
    """The shipped cap is 25 MB: a REAL 26 MB part is refused on its own size, and no file is left."""
    store_root = root_of(tmp_path)
    body = b"\0" * (26 * 1024 * 1024)

    with pytest.raises(files.FileRefused) as refused:
        await files.store(7, files.Upload(filename="track.acmi", data=body),
                          root=store_root, max_file_mb=25)

    assert str(refused.value) == files.TOO_BIG.format("track.acmi", 25)
    assert _names_on_disk(store_root, 7) == []


@pytest.mark.asyncio
async def test_a_chunked_read_over_the_cap_is_refused_on_its_running_total(tmp_path):
    """A stream that lies about its length is stopped while reading, and its partial file is gone."""
    store_root = root_of(tmp_path)
    chunk = b"y" * (512 * 1024)

    def lying() -> list[bytes]:
        return [chunk] * 8                     # 4 MB claimed as nothing at all

    with pytest.raises(files.FileRefused) as refused:
        await files.store(7, files.Upload(filename="acmi.log", data=lying(), declared_size=None),
                          root=store_root, max_file_mb=1)
    assert str(refused.value) == files.TOO_BIG.format("acmi.log", 1)
    assert _names_on_disk(store_root, 7) == [], "the partial file of a refused read must be removed"


def test_a_batch_over_the_per_ticket_cap_is_refused(tmp_path):
    """Eleven in one call is refused before anything is looked at or written."""
    eleven = [upload(f"shot{index}.png", b"x") for index in range(11)]
    with pytest.raises(files.FileRefused) as refused:
        files.check(eleven, settings())
    assert str(refused.value) == files.TOO_MANY.format(10)
    assert files.check(eleven[:10], settings()) == eleven[:10]


def test_the_cap_of_a_ticket_is_the_configured_one(tmp_path):
    """The cap is read from the config, so a small installation may refuse two files."""
    three = [upload(f"log{index}.txt", b"x") for index in range(3)]
    with pytest.raises(files.FileRefused) as refused:
        files.check(three, settings(max_files=2))
    assert str(refused.value) == files.TOO_MANY.format(2)


@pytest.mark.asyncio
async def test_a_parent_folder_that_leaves_the_store_is_refused(tmp_path):
    """The comparison is on REAL paths: a ticket folder symlinked outside the root is refused."""
    pytest.importorskip("pathlib")
    outside = tmp_path / "outside"
    outside.mkdir()
    store_root = root_of(tmp_path)
    store_root.mkdir()
    try:
        (store_root / "7").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create a directory symlink")
    with pytest.raises(files.FileRefused) as refused:
        await files.store(7, upload("acmi.zip"), root=store_root, max_file_mb=25)
    assert str(refused.value) == files.OUTSIDE_ROOT.format("acmi.zip")
    assert list(outside.iterdir()) == [], "nothing may be written outside the store"


# ------------------------------------------------------------- the stored name, and the write

@pytest.mark.asyncio
async def test_the_stored_name_is_a_uuid_and_the_validated_suffix(tmp_path):
    """The client's name never reaches the disk; the extension travels lower-cased."""
    result = await stored(tmp_path, "Ban-Evidence.PNG")

    assert result.filename == "Ban-Evidence.PNG", "the ORIGINAL name is what a download answers"
    assert result.stored_name == f"{uuid.UUID(result.stored_name[:32], version=4).hex}.png"
    assert result.stored_name.endswith(".png")
    assert result.path.name == result.stored_name
    assert result.size_bytes == len(b"payload")
    assert result.path.read_bytes() == b"payload"


@pytest.mark.asyncio
async def test_the_write_is_exclusive_and_never_unlinks_a_file_it_did_not_create(tmp_path,
                                                                               monkeypatch):
    """A colliding name raises ``FileExistsError`` and the file already there keeps its bytes."""
    monkeypatch.setattr(files, "new_name", lambda suffix: "0" * 32 + suffix)
    first = await files.store(7, upload("first.txt", b"one"), root=root_of(tmp_path),
                              max_file_mb=25)

    with pytest.raises(FileExistsError):
        await files.store(7, upload("second.txt", b"two"), root=root_of(tmp_path), max_file_mb=25)

    assert first.path.read_bytes() == b"one", "the first file must survive the collision"


@pytest.mark.asyncio
async def test_a_write_that_fails_is_unlinked(tmp_path):
    """Any failure other than the collision removes the file THIS call created."""

    def exploding():
        yield b"half"                         # the partial file is really on disk ...
        raise OSError("the disk went away")   # ... and the read (or the write) then fails

    with pytest.raises(OSError):
        await files.store(7, files.Upload(filename="acmi.zip", data=exploding()),
                          root=root_of(tmp_path), max_file_mb=25)
    assert _names_on_disk(root_of(tmp_path), 7) == []


@pytest.mark.asyncio
async def test_each_ticket_gets_its_own_folder(tmp_path):
    """``<root>/<ticket_id>/``: two tickets never share a folder, and 7 is not 70."""
    store_root = root_of(tmp_path)
    one = await files.store(7, upload("a.txt", b"a"), root=store_root, max_file_mb=25)
    two = await files.store(70, upload("b.txt", b"b"), root=store_root, max_file_mb=25)

    assert one.path.parent == store_root / "7"
    assert two.path.parent == store_root / "70"


@pytest.mark.asyncio
async def test_the_path_of_a_stored_name_round_trips_and_refuses_a_traversal(tmp_path):
    """A stored name is what the DL route is handed; it must resolve inside the root or not at all."""
    store_root = root_of(tmp_path)
    result = await files.store(7, upload("acmi.zip"), root=store_root, max_file_mb=25)

    assert files.absolute(store_root, 7, result.stored_name) == result.path
    for bad in ("../7/" + result.stored_name, "/etc/passwd", "sub/x.zip", "", None, "..",
                "7\\" + result.stored_name):
        assert files.absolute(store_root, 7, bad) is None


def test_a_stored_name_answers_the_RESOLVED_path_it_was_checked_on(tmp_path):
    """The path a route opens is the one containment was verified on, never the unresolved one.

    A ticket folder that is a link INSIDE the store is the case: both spellings stay in the root, so
    containment alone cannot tell them apart — what the route hands to ``FileResponse`` must be the
    path the check read, not a path that only resolves there.
    """
    store_root = tmp_path / "store"
    (store_root / "8").mkdir(parents=True)
    (store_root / "8" / "abc.zip").write_bytes(b"payload")
    try:
        (store_root / "7").symlink_to(store_root / "8", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create a directory symlink")

    found = files.absolute(store_root, 7, "abc.zip")

    assert found is not None
    assert found == store_root / "8" / "abc.zip", "absolute answered the unresolved path"
    assert not found.is_symlink()


def test_a_stored_name_whose_link_leaves_the_root_is_refused(tmp_path):
    """The containment check reads the RESOLVED path: a link out of the root answers ``None``."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.zip").write_bytes(b"top secret")
    store_root = tmp_path / "store"
    (store_root / "7").mkdir(parents=True)
    try:
        (store_root / "7" / "abc.zip").symlink_to(outside / "secret.zip")
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create a file symlink")

    assert files.absolute(store_root, 7, "abc.zip") is None


# --------------------------------------------------------------- wiping, and the download name

@pytest.mark.asyncio
async def test_a_discard_removes_the_file_and_a_missing_one_is_a_debug_line(tmp_path, caplog):
    """A close must never fail because a file was already gone."""
    result = await stored(tmp_path, "acmi.zip")
    files.discard(result.path)
    assert not result.path.exists()

    with caplog.at_level("DEBUG", logger="plugins.tickets.files"):
        files.discard(result.path)            # already gone
        files.discard_all(root_of(tmp_path), 7, [result.stored_name])
    assert not caplog.records or all(record.levelname != "ERROR" for record in caplog.records)


@pytest.mark.asyncio
async def test_every_file_of_a_ticket_is_discarded_by_its_stored_name(tmp_path):
    """``discard_all`` is what a close calls after its transaction commits."""
    store_root = root_of(tmp_path)
    names = [result.stored_name for result in
             [await files.store(7, upload("a.txt", b"a"), root=store_root, max_file_mb=25),
              await files.store(7, upload("b.log", b"b"), root=store_root, max_file_mb=25)]]

    files.discard_all(store_root, 7, names)
    assert _names_on_disk(store_root, 7) == []


@pytest.mark.parametrize("original, plain", [
    ("acmi.zip", "acmi.zip"),
    ("report \"2026\".log", "report2026.log"),
    ("Überflug.txt", "berflug.txt"),
    ("a\r\nb.txt", "ab.txt"),
])
def test_the_download_name_is_the_original_through_the_shared_sanitiser(original, plain):
    """A quote or a CR in a name must never become a header: ``core.http_names`` builds the value."""
    value = files.header(original)

    assert value.startswith("attachment; filename=\"")
    assert f'filename="{plain}"' in value
    assert "\r" not in value and "\n" not in value
    assert value.count('"') == 2, "one pair of quotes, never a second"
    if plain != original:
        assert "filename*=UTF-8''" in value, "the original travels percent-encoded"


# ------------------------------------------------------------------- the configured block

def test_the_settings_are_the_shipped_ones_when_nothing_is_configured():
    """A fresh install with no ``tickets.yaml`` must still have a store."""
    resolved = files.settings({})
    assert resolved == {"dir": "config/tickets/attachments", "max_file_mb": 25, "max_files": 10}


def test_an_unusable_setting_is_a_warning_and_the_shipped_value_applies(caplog):
    """A cap of 0 MB or a batch of 'ten' would make the desk unusable: fail closed to the default."""
    with caplog.at_level("WARNING", logger="plugins.tickets.files"):
        resolved = files.settings({"attachments": {"max_file_mb": 0, "max_files": "ten",
                                                   "dir": ""}})
    assert resolved["max_file_mb"] == 25
    assert resolved["max_files"] == 10
    assert resolved["dir"] == "config/tickets/attachments"
    assert any(record.levelname == "WARNING" for record in caplog.records)


def test_a_stated_setting_is_used(tmp_path):
    resolved = files.settings({"attachments": {"dir": str(tmp_path), "max_file_mb": 5,
                                               "max_files": 3}})
    assert resolved == {"dir": str(tmp_path), "max_file_mb": 5, "max_files": 3}


def test_the_root_is_the_configured_directory(tmp_path):
    assert files.root({"attachments": {"dir": str(tmp_path / "store")}}) == tmp_path / "store"


def test_an_upload_can_be_built_from_a_surface_part():
    """The surfaces hand over their OWN part; ``Upload`` is the one shape the store reads."""

    class Part:
        filename = "acmi.zip"
        content_type = "application/zip"

        def __init__(self):
            self._body = b"payload"

        def read(self, size: int = -1) -> bytes:
            body, self._body = self._body, b""
            return body

    part = files.Upload.from_part(Part())
    assert part.filename == "acmi.zip"
    assert part.mime == "application/zip"
    assert part.declared_size is None


def test_an_empty_file_input_is_not_a_file():
    """A part with an empty name is a file input nobody used — never a file to refuse."""
    class Part:
        def __init__(self, name):
            self.filename = name

    kept = files.chosen([Part(""), Part("   "), Part("track.acmi")])
    assert [part.filename for part in kept] == ["track.acmi"], kept
    assert files.chosen([]) == []


def test_every_surface_passes_its_parts_through_the_one_filter():
    """The empty-name rule lives in ONE function, and every transport calls it.

    A transport that collects its form's parts itself would refuse a plain submit on a browser
    that sends an empty part — the reporter's "I attached nothing" ticket would never be filed.
    """
    from pathlib import Path as _Path

    root = _Path(__file__).resolve().parent.parent
    surfaces = {
        "services/webservice/pages/site_tickets.py": "ticket_files.chosen(",
        "plugins/tickets/webui.py": "files.chosen(",
    }
    for relative, marker in surfaces.items():
        source = (root / relative).read_text(encoding="utf-8")
        assert marker in source, f"{relative} collects its form parts without the empty-name filter"


def _names_on_disk(root: Path, ticket_id: int) -> list[str]:
    """Everything actually left in one ticket's folder."""
    folder = Path(root) / str(ticket_id)
    return sorted(entry.name for entry in folder.iterdir()) if folder.is_dir() else []
