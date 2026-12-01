"""Every page that draws the shared setting row links the sheet that styles it.

``settings-scope.css`` defines the row the config editors share: ``.st-row`` / ``.st-lab`` / ``.st-w``
— the two-column grid that lines a label up with its control (``.st-lab .kk`` carries the key and
the ``optional`` marker with a gap between them). A page that reuses ``editor.field_row`` (or writes
``st-row`` / ``st-lab`` by hand) without linking that sheet renders the row unstyled: the markers run
together as ``role_idoptional`` and the control column loses its alignment.

This is a CLASS pin, not a page pin. A page's dependency CLOSURE is followed through ``include`` /
``import`` / ``from`` so a partial or a macro module counts against the page that renders it. The
next page that copies the markup therefore fails here instead of shipping unstyled — the same defect
the console sheet rule exists to prevent.
"""
from __future__ import annotations

import re
from pathlib import Path

from services.webservice.pages import squadrons as squadrons_page

TEMPLATES = Path(squadrons_page.__file__).parent.parent / "templates"

#: The markup that makes a template depend on the shared row's sheet.
ROW_MARKUP = re.compile(r"editor\.field_row|\bclass=\"st-row|\bclass=\"st-lab")

#: A template's dependency edges: ``{% include "x" %}``, ``{% import "x" as ... %}`` and
#: ``{% from "x" import ... %}`` all name the same kind of file.
DEPENDENCY = re.compile(r'{%\s*(?:include|import|from)\s+"([^"]+)"')

#: A template that extends another is a PAGE; one that only defines macros or a fragment is not.
EXTENDS = re.compile(r'{%\s*extends\s+"([^"]+)"')

#: The head block, where a page's own stylesheet links live.
HEAD = re.compile(r"{%\s*block head\s*%}(.*?){%\s*endblock\s*%}", re.S)

#: The link itself, whatever the cache-busting suffix.
SHEET = re.compile(r'<link[^>]+href="[^"]*settings-scope\.css[^"]*"')


def _source(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


def _closure(name: str, seen: frozenset[str] = frozenset()) -> set[str]:
    """Every template ``name`` pulls in, transitively, plus ``name`` itself."""
    if name in seen:
        return set()
    seen = seen | {name}
    found = {name}
    for dependency in DEPENDENCY.findall(_source(name)):
        found |= _closure(dependency, seen)
    return found


def _pages() -> dict[str, str]:
    """Every page template, by name — the templates that extend a base."""
    return {path.name: path.read_text(encoding="utf-8")
            for path in sorted(TEMPLATES.glob("*.html"))
            if EXTENDS.search(path.read_text(encoding="utf-8"))}


def _head(source: str) -> str:
    match = HEAD.search(source)
    return match.group(1) if match else ""


def _draws_row(name: str) -> bool:
    return any(ROW_MARKUP.search(_source(part)) for part in _closure(name))


def test_every_page_that_draws_the_shared_row_links_its_sheet():
    """The ratchet: a page whose closure draws ``.st-row`` must link ``settings-scope.css``."""
    offenders = []
    for name, source in _pages().items():
        if not _draws_row(name):
            continue
        if not SHEET.search(_head(source)):
            offenders.append(name)
    assert offenders == [], (
        "pages that draw the shared .st-row without linking settings-scope.css: "
        f"{offenders}")


def test_the_squadron_form_is_in_that_set_and_carries_the_cache_buster():
    """The form page is one of the pages the ratchet covers — and links the versioned sheet."""
    source = _source("squadron_form.html")
    assert _draws_row("squadron_form.html"), "the form page no longer draws editor.field_row"
    assert re.search(r'<link[^>]+href="/static/settings-scope\.css\?v=\{\{ asset_version \}\}"',
                     _head(source)), "the form page's head does not link the versioned sheet"


def test_the_partials_are_judged_through_the_page_that_renders_them():
    """A fragment is not a page: its dependency is charged to the page that includes it."""
    assert "music_body.html" in _closure("server_detail.html")
    assert "music_body.html" not in _pages(), "the fragment is not a page"
    assert _draws_row("server_detail.html")
    assert SHEET.search(_head(_source("server_detail.html")))
