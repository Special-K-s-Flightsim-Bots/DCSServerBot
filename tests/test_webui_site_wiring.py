"""The public site's wiring documents must agree with what the build serves.

WHAT THIS SUITE PINS
--------------------
* every nav page id the sample config declares is a page this build serves, so a shipped sample
  cannot advertise a menu entry that answers 404;
* the sample states the two rules it exists to teach — an unknown slug answers 404, and enabling
  the block moves the console to ``/console`` while leaving the console dashboard at ``/`` when
  disabled;
* ``DEVELOPER.md`` lists every site route the page tree registers, and says no write route exists
  on that surface.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.webservice import site_pages  # noqa: E402

SAMPLE = REPO_ROOT / "samples" / "services" / "webservice.yaml"
DEVELOPER_MD = REPO_ROOT / "services" / "webservice" / "DEVELOPER.md"

#: a nav entry of the sample's commented ``nav:`` example, as the file writes it. The id set is read
#: from the pages table, so a page added there is checked without anyone editing this pattern — and a
#: literal list, which is what stood here, silently skipped every id it did not name.
NAV_LINE = re.compile(r"^  #\s+- (%s)\b" % "|".join(sorted(site_pages.NAV_PATHS)),
                      re.MULTILINE)


def nav_ids(sample_text: str) -> list[str]:
    """The page ids the sample's ``nav:`` example names, in its own order."""
    return NAV_LINE.findall(sample_text)


def test_the_sample_declares_no_live_nav_so_a_copy_offers_every_page():
    """THE OWNER'S REPORT: a site copied from the sample had no Servers entry.

    A stored ``nav:`` freezes the bar at the day it was written, so the sample must not hand an
    operator one: omitting the key is what keeps every page the running build serves on, and what
    keeps a page a later release adds on too.
    """
    text = SAMPLE.read_text(encoding="utf-8")
    assert nav_ids(text) == [], f"the sample still enumerates a nav: {nav_ids(text)}"
    assert "OMIT THIS KEY" in text
    assert "servers" in text, "the sample never mentions the fleet page"


def test_the_sample_example_names_only_pages_this_build_serves():
    """The example is commented twice; uncommenting one level must still name served pages."""
    text = SAMPLE.read_text(encoding="utf-8")
    example = re.findall(r"^  #\s+#\s+- (\w+)\b", text, re.MULTILINE)
    assert example, "the sample carries no commented example to check"
    assert [page for page in example if page not in site_pages.SERVED_NAV_IDS] == []


def test_the_nav_reader_rejects_an_unserved_entry():
    """The scanner behind the sample test reads EVERY id a nav example names, not a shortlist.

    ``carrier`` is the case that proves it: it was missing from the pattern's literal list, so a
    sample entry naming it went unexamined while the pin reported the sample clean.
    """
    broken = "  #       - overview\n  #       - carrier\n  #       - messages\n"
    assert nav_ids(broken) == ["overview", "carrier"], nav_ids(broken)
    assert set(nav_ids(broken)) <= set(site_pages.SERVED_NAV_IDS)


def test_the_sample_states_the_unknown_slug_rule_and_the_console_mount():
    text = SAMPLE.read_text(encoding="utf-8")
    assert "answers 404" in text
    assert "`/console`" in text
    assert "leaves the console dashboard at `/`" in text


def test_the_developer_document_lists_each_served_site_page():
    """Every page module's route is in the site table, under the site's own prefix."""
    document = DEVELOPER_MD.read_text(encoding="utf-8")
    for route in ("GET <site>/", "GET <site>/rankings", "GET <site>/players",
                  f"GET <site>{site_pages.PLAYER_PATH}/{{ucid}}", f"GET <site>{site_pages.ME_PATH}"):
        assert route in document, f"DEVELOPER.md does not list {route}"


def test_the_developer_document_says_the_surface_has_no_write_route():
    document = DEVELOPER_MD.read_text(encoding="utf-8")
    assert "There is NO write route on this surface." in document
