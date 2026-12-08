"""``Content-Disposition`` names: the helper's rule, and the six download sites using it.

A stored recording, mission or log name reaches the response header from a database row or a file
name, so it is untrusted: a ``"`` closes the quoted ``filename=`` value early and a CR or LF makes
the header illegal (the client sees a 500 or a dropped connection). ``core.http_names`` is the ONE
place that turns such a name into a legal value, and this module pins both halves:

* the helper's rule — the plain token carries only ``[A-Za-z0-9._-]``, a name that lost anything
  still arrives readable through the RFC 6266 ``filename*=UTF-8''…`` parameter, and an ordinary
  name is named exactly by the plain form with no second parameter;
* the WIRING — every module that answers a download builds its header through the helper, so a
  site cannot reintroduce an f-string that interpolates a stored name.

The per-surface ordinary-case pins live beside each route's own tests (a mission named
``Training.miz``, a recording named ``rec-2.acmi``, a node log named ``dcssb-dcs-b-01.log``), and
the hostile-name cases are driven through the real routes there as well.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from core.http_names import DEFAULT_DOWNLOAD_NAME, content_disposition, safe_name

REPO = Path(__file__).resolve().parent.parent

#: every module that answers a file, and the number of headers it composes.
DOWNLOAD_SITES = {
    "plugins/tacview/api.py": 1,
    "services/webservice/pages/site_replays.py": 1,
    "services/webservice/pages/nodes.py": 1,
    "services/webservice/pages/server_detail.py": 2,
    "services/webservice/pages/site_me.py": 1,
}


def _legal(value: str) -> None:
    """Assert *value* is a usable header value: no control character, one quoted token."""
    assert "\r" not in value and "\n" not in value, f"a control character reached the header: {value!r}"
    assert all(character.isprintable() for character in value), value
    assert value.count('"') == 2, f"a bare quote reached the header: {value!r}"
    assert value.startswith("attachment; "), value


# ------------------------------------------------------------------ 1. the helper's own rule


def test_an_ordinary_name_is_named_by_the_plain_form_alone():
    """The common case gains nothing: no extra parameter, byte-identical header."""
    assert content_disposition("Training.miz") == 'attachment; filename="Training.miz"'
    assert content_disposition("dcssb-dcs-b-01.log") == \
        'attachment; filename="dcssb-dcs-b-01.log"'
    assert content_disposition("rec-2-Pilot07.acmi") == \
        'attachment; filename="rec-2-Pilot07.acmi"'


@pytest.mark.parametrize("stored", ['rec"x.acmi', "rec\nx.acmi", "rec\r\nx.acmi",
                                    "rec\x00x.acmi"],
                         ids=["quote", "newline", "crlf", "nul"])
def test_a_hostile_name_answers_a_legal_header(stored):
    header = content_disposition(stored)
    _legal(header)
    assert 'filename="recx.acmi"' in header, header
    assert "filename*=UTF-8''" in header, "the readable name was dropped"


@pytest.mark.parametrize("stored", ["Übung-1.acmi", "训练.acmi", "Sortie d'été.acmi"])
def test_a_non_ascii_name_still_arrives_readable(stored):
    header = content_disposition(stored)
    _legal(header)
    assert "filename*=UTF-8''" in header, header
    encoded = header.split("filename*=UTF-8''", 1)[1]
    from urllib.parse import unquote

    assert unquote(encoded) == stored, "the percent-encoded parameter does not carry the name"
    assert all(ord(character) < 128 for character in header), "a header value must stay ASCII"


def test_a_name_of_nothing_falls_back():
    """A name that sanitises away answers the fallback, and adds no parameter for it."""
    assert safe_name("") == DEFAULT_DOWNLOAD_NAME
    assert safe_name("...") == DEFAULT_DOWNLOAD_NAME
    assert content_disposition("", "mission.miz") == 'attachment; filename="mission.miz"'
    relative = content_disposition("../..", "node.log")
    assert 'filename="node.log"' in relative, relative


def test_the_disposition_is_the_callers():
    assert content_disposition("x.acmi", disposition="inline").startswith("inline; ")


# ------------------------------------------------------- 2. every download site uses the helper


@pytest.mark.parametrize("relative,headers", sorted(DOWNLOAD_SITES.items()))
def test_the_site_builds_every_header_through_the_helper(relative, headers):
    """A module with a download calls ``content_disposition`` for EACH header it composes.

    Equal counts are the ratchet: a site that kept one f-string (or added a second download with its
    own) reds here, because the helper calls and the ``Content-Disposition`` keys no longer pair up.
    """
    source = (REPO / relative).read_text(encoding="utf-8")
    assert source.count('"Content-Disposition"') == headers, relative
    assert source.count("content_disposition(") == headers, (
        f"{relative}: a Content-Disposition header is built without core.http_names.content_disposition")
    assert not re.search(r"filename=\\\"\{", source), (
        f"{relative}: a name is interpolated into the quoted filename token")


def test_no_module_interpolates_a_name_into_the_quoted_filename_token():
    """The sweep over the whole tree: the one precedent spelling must not come back anywhere."""
    offenders = []
    for path in list((REPO / "plugins").rglob("*.py")) + list((REPO / "services").rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "Content-Disposition" not in text:
            continue
        for line in text.splitlines():
            if "filename=" in line and "{" in line and "content_disposition(" not in line:
                offenders.append(f"{path.relative_to(REPO)}: {line.strip()}")
    assert not offenders, "an interpolated filename token: " + "; ".join(offenders)
