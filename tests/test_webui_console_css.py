"""CSS pins for the console: the no-wrap log, the one scrollbar widget, and no dead tile CSS.

Read out of ``static/shell.css`` as text: ``white-space: pre`` keeps one log line on one line; exactly
ONE scrollbar mechanism is declared per engine (the standard pair only inside ``@supports not
selector(::-webkit-scrollbar)``, so it is never overridden, and the WebKit rules cover both axes from
one geometry variable); and the retired ``.kpi`` block is asserted ABSENT rather than merely unused."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

SHEET = (Path(__file__).resolve().parent.parent
         / "services" / "webservice" / "static" / "shell.css")

#: the properties only the standard (non-WebKit) scrollbar mechanism understands, and which
#: Chromium would therefore prefer over the ``::-webkit-*`` rules if they were declared at all
STANDARD_PAIR = ("scrollbar-width", "scrollbar-color")

#: the engine gate the fix uses. `selector(::-webkit-scrollbar)` is true in Chromium/Safari and
#: false in Firefox, so `not …` addresses exactly the engine that has no WebKit pair.
GATE = "@supports not selector(::-webkit-scrollbar)"


def _selector_pattern(selector: str) -> str:
    """A regex for *selector* that treats CSS-insignificant whitespace as insignificant.

    Whitespace between the selectors of a ``:is()`` list (after a comma) and around a block's ``{``
    does not change the rule a browser applies, so pinning one spelling of the file is a test that
    breaks on reformatting and then gets "fixed" by weakening it. This normalises both sides: a comma
    allows whitespace around it, any other whitespace run in the selector becomes ``\\s+``, and the
    caller may write either the tight or the spaced form.
    """
    parts = []
    for char in selector:
        if char == ",":
            parts.append(r"\s*,\s*")
        elif char.isspace():
            parts.append(r"\s+")
        else:
            parts.append(re.escape(char))
    return "".join(parts)



@pytest.fixture(scope="module")
def sheet() -> str:
    """The stylesheet with CSS comments removed.

    Comments are stripped on purpose: a rule is what a browser parses, and a comment that *names* a
    property (the scrollbar block explains the defect by quoting `scrollbar-width`/`scrollbar-color`)
    must not be read as a declaration by the assertions below — nor, when the tiles are retired,
    must the sentence explaining WHY the `.kpi` block is gone make its own absence test fail.
    """
    return re.sub(r"/\*.*?\*/", "", SHEET.read_text(encoding="utf-8"), flags=re.S)


def _rule(sheet: str, selector: str) -> str:
    """The body of the ``selector { … }`` block — the one the scrollbar/log pins read.

    Fails loudly when the rule is missing entirely, so a renamed selector is a named failure
    rather than an empty-string assertion that passes.
    """
    match = re.search(_selector_pattern(selector) + r"\s*\{([^}]*)\}", sheet)
    assert match, f"the stylesheet declares no `{selector}` rule"
    return match.group(1)


def _gate_body(sheet: str) -> str:
    """The body of the ``@supports`` block (one nesting level of braces)."""
    match = re.search(_selector_pattern(GATE), sheet)
    assert match, "the @supports engine gate is gone"
    start = match.end()
    depth = 0
    for index in range(sheet.index("{", start), len(sheet)):
        if sheet[index] == "{":
            depth += 1
        elif sheet[index] == "}":
            depth -= 1
            if depth == 0:
                return sheet[sheet.index("{", start) + 1:index]
    raise AssertionError("the @supports gate block is not closed")


# ---------------------------------------------------------------- 1. the log does not wrap

def test_the_log_ships_the_no_wrap_rule(sheet):
    """One log line stays one line: ``white-space: pre``, never a wrapping value."""
    body = _rule(sheet, ".log")
    declared = re.search(r"white-space:\s*([a-z-]+)", body)
    assert declared, "`.log` declares no white-space: the no-wrap rule is gone"
    assert declared.group(1) == "pre", (
        "`.log` must be white-space: pre (one line = one line); "
        f"it is now `{declared.group(1)}`")


# ---------------------------------------------------------------- 2. one scrollbar, both axes

def test_the_standard_scrollbar_pair_is_declared_only_inside_the_engine_gate(sheet):
    """The standard pair away from Chromium — nowhere but the ``@supports`` block.

    This is the assertion that keeps the two bars the same widget: declared once outside the gate
    (as the old sheet did, next to the WebKit rules) Chromium ignores every ``::-webkit-*`` rule
    below and paints the platform scrollbar on each axis independently.
    """
    gate = _gate_body(sheet)
    for prop in STANDARD_PAIR:
        assert prop in gate, f"the gate block no longer declares `{prop}` for Firefox"
        outside = re.sub(re.escape(gate), "", sheet, count=1)
        # count the *declarations*, not the doc comment mentions
        declarations = re.findall(rf"(?<![\w-]){prop}\s*:", outside)
        assert declarations == [], (
            f"`{prop}` is declared {len(declarations)}x OUTSIDE the engine gate — in Chromium the "
            "standard pair wins and undoes the WebKit scrollbar rules")


def test_the_webkit_scrollbar_rules_cover_both_axes_from_one_variable(sheet):
    """Chromium/Safari get the WebKit pair: one width/height variable, track, thumb, corner, no
    steppers — the properties that make the vertical and the horizontal bar identical.

    The same rules cover every scrolling reader the sheet paints: the log, `.sbar` and the
    completion popup's list (`ul.CodeMirror-hints`, a body-level element the addon builds).
    """
    gutter = _rule(sheet, ":is(.log,.sbar,ul.CodeMirror-hints)::-webkit-scrollbar")
    width = re.search(r"width:\s*([^;]+);", gutter)
    height = re.search(r"height:\s*([^;]+);", gutter)
    assert width and height, "the WebKit scrollbar rule no longer sets both axes"
    assert width.group(1).strip() == height.group(1).strip() == "var(--sbar)", (
        "both axes must read ONE variable (--sbar), not two hand-kept numbers")
    for selector in (":is(.log,.sbar,ul.CodeMirror-hints)::-webkit-scrollbar-track",
                     ":is(.log,.sbar,ul.CodeMirror-hints)::-webkit-scrollbar-thumb",
                     ":is(.log,.sbar,ul.CodeMirror-hints)::-webkit-scrollbar-corner",
                     ":is(.log,.sbar,ul.CodeMirror-hints)::-webkit-scrollbar-button"):
        assert re.search(_selector_pattern(selector) + r"\s*\{", sheet), f"`{selector}` is gone"
    # the scroll region class the tabs' table and the nav ride on is covered by the same rules
    assert re.search(_selector_pattern(":is(.log,.sbar,ul.CodeMirror-hints)"), sheet), (
        "the one-scrollbar selector list is gone")


def test_the_scrollbar_geometry_token_is_declared_once(sheet):
    """``--sbar`` has one owner (``:root``); the two axes are equal by construction."""
    root = _rule(sheet, ":root")
    declared = re.findall(r"--sbar:\s*([^;]+);", root)
    assert declared, "--sbar is not declared in :root"
    assert len(re.findall(r"--sbar\s*:", sheet)) == len(declared), (
        "--sbar is declared outside :root as well — the two axes can drift apart again")


# ---------------------------------------------------------------- 3. the retired tiles leave nothing

def test_the_retired_kpi_tiles_have_no_css_left(sheet):
    """The tiles are gone from the page, so their rules are gone from the sheet (no dead CSS)."""
    assert not re.search(r"(?<![\w-])\.kpi(?![\w-])", sheet), \
        "the .kpi tile block still ships: nothing renders it"


# ---------------------------------------------------------------- 4. the select popup list

def test_the_select_popup_list_is_painted_by_the_sheet(sheet):
    """The ``<option>`` popup is drawn in the SHELL's colours, not the platform's.

    ``color-scheme: dark`` only TINTS the popup; Windows still draws the option list white-on-grey
    unless the stylesheet names the row colours. The rule and its ``:checked``/``:hover`` states must
    exist, and both colours and their states must come from the shell's OWN custom properties — a raw
    colour here would stop following the palette the way every other control does.
    """
    body = _rule(sheet, "option")
    background = re.search(r"background:\s*([^;]+);", body)
    colour = re.search(r"color:\s*([^;]+);", body)
    assert background and "var(--" in background.group(1), \
        "the option popup background must read a shell token"
    assert colour and "var(--" in colour.group(1), \
        "the option popup text colour must read a shell token"
    # the two states the popup draws: the chosen row and the row under the pointer
    states = re.search(_selector_pattern("option:checked, option:hover") + r"\s*\{([^}]*)\}", sheet)
    assert states, "the option popup declares no :checked / :hover state"
    assert re.search(r"background:\s*var\(--", states.group(1)) and \
        re.search(r"color:\s*var\(--", states.group(1)), \
        "the option states must also read shell tokens"


# ---------------------------------------------------------------- 5. the nested group's gutter

def test_a_group_marker_sits_in_the_parents_key_column(sheet):
    """A group's legend and its body share ONE left edge — the parent's key column (item 3).

    The fieldset's own horizontal padding and the legend's pushed a nested group's body right of the
    enclosing key column and its marker right of its own values, so nesting read as a staircase. Both
    are zero now, which is what the rendered-HTML assertion in ``test_webui_configgen`` relies on to
    say the group is one block.
    """
    sec = re.search(r"padding:\s*([^;]+);", _rule(sheet, ".cfg-sec"))
    assert sec, "`.cfg-sec` declares no padding"
    parts = sec.group(1).split()
    # a CSS padding shorthand: 1 value = all four; 3 = top / left+right / bottom; 4 = top/right/bottom/left
    n = len(parts)
    horizontal = parts[0] if n == 1 else (parts[1] if n == 3 else (parts[3] if n == 4 else None))
    assert horizontal == "0", \
        f"`.cfg-sec` must carry NO left/right padding so a group's body aligns with the parent key " \
        f"column; it is `{sec.group(1).strip()}`"
    legend = re.search(r"padding:\s*([^;]+);", _rule(sheet, ".cfg-sec > legend"))
    assert legend and legend.group(1).strip() == "0", \
        f"`.cfg-sec > legend` must carry NO padding so the marker aligns with its own values; it is " \
        f"`{legend.group(1).strip() if legend else None}`"


# ------------------------------------------------- 6. the Expert Mode editor: the palette, not literals

#: The editor's own ground (``.cfg-editor .CodeMirror`` paints ``var(--ground-2)``). Every token colour
#: is measured against THIS, not against the page.
EDITOR_GROUND = "--ground-2"

#: Every YAML token class the vendored yaml mode can emit, and the shell token that must paint it.
#: A rule that names a token but reads NO variable is the defect the operator reported: CodeMirror's light
#: theme ships literals (``.cm-s-default .cm-atom`` is ``#221199`` — the "dark blue") and, loaded from
#: the ``head`` block AFTER shell.css, it used to win the specificity tie and paint the editor.
EDITOR_TOKENS = {
    ".cfg-editor .CodeMirror .cm-keyword, .cfg-editor .CodeMirror .cm-atom": "--link",
    ".cfg-editor .CodeMirror .cm-string": "--run",
    ".cfg-editor .CodeMirror .cm-number": "--accent",
    ".cfg-editor .CodeMirror .cm-comment": "--text-3",
    ".cfg-editor .CodeMirror .cm-meta": "--pause",
    ".cfg-editor .CodeMirror .cm-def, .cfg-editor .CodeMirror .cm-variable": "--text",
    ".cfg-editor .CodeMirror .cm-error": "--danger",
}

#: WCAG AA for normal-size text — the bar a syntax colour has to clear on the editor's dark ground.
AA_NORMAL = 4.5


def _hex(text: str) -> tuple:
    """The ``#rrggbb``/``#rgb`` literal as an (r, g, b) triple."""
    text = text.strip().lstrip("#")
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    assert len(text) == 6, f"not a 6-digit hex colour: {text!r}"
    return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))


def _root_var(sheet: str, name: str) -> str:
    """The literal value of a custom property declared in ``:root`` (the palette's one owner)."""
    found = re.search(rf"{re.escape(name)}:\s*([^;]+);", _rule(sheet, ":root"))
    assert found, f"`{name}` is not declared in :root"
    return found.group(1).strip()


def _luminance(rgb: tuple) -> float:
    def channel(value: float) -> float:
        value /= 255
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: tuple, b: tuple) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_the_editor_token_colours_are_palette_variables_not_literals(sheet):
    """Every syntax colour reads a ``var(--…)`` token, never a hard-coded colour.

    A literal here is what stops the editor following the palette — and, worse, is exactly how the
    vendored light theme's unreadable "dark blue" gets back in.
    """
    for selector, token in EDITOR_TOKENS.items():
        body = _rule(sheet, selector)
        declared = re.search(r"color:\s*([^;]+);", body)
        assert declared, f"`{selector}` declares no color"
        value = declared.group(1).strip()
        assert value == f"var({token})", \
            f"`{selector}` must read `var({token})`; it is `{value}`"


def test_the_editor_token_rules_out_specify_the_vendored_light_theme(sheet):
    """Each token rule carries the ``.CodeMirror`` step, so it beats ``.cm-s-default .cm-*``.

    The vendored codemirror.min.css paints its tokens at specificity 0,2,0 and is pulled in AFTER
    shell.css, so a 0,2,0 rule of ours would LOSE the tie; the extra class makes ours 0,3,0.
    """
    for selector in EDITOR_TOKENS:
        for part in selector.split(","):
            part = part.strip()
            assert ".cfg-editor" in part and ".CodeMirror" in part, \
                f"`{part}` must be scoped `… .cfg-editor .CodeMirror .cm-…` to out-specify the vendored theme"


def test_every_editor_token_is_readable_on_the_editor_ground(sheet):
    """Contrast of each token against the editor's own dark ground, asserted (a colour that is merely
    DIFFERENT from the background is not the same as one that is READABLE)."""
    ground = _hex(_root_var(sheet, EDITOR_GROUND))
    worst = []
    for selector, token in EDITOR_TOKENS.items():
        ratio = _contrast(_hex(_root_var(sheet, token)), ground)
        worst.append((ratio, token, selector))
        assert ratio >= AA_NORMAL, \
            f"`{selector}` ({token}) is {ratio:.2f}:1 on {EDITOR_GROUND} — below AA ({AA_NORMAL})"
    # a written-out record of the measured values, newest run included, so a regression names itself
    worst.sort()
    print("editor token contrast vs %s: %s" % (
        EDITOR_GROUND, ", ".join(f"{tok}={ratio:.2f}" for ratio, tok, _ in worst)))


def test_the_status_line_reserves_a_fixed_height(sheet):
    """The validation line is a FIXED-height block, so a verdict arriving/changing/clearing can never
    move the editor under the operator's caret.

    ``min-height`` alone is the defect: it reserves the FLOOR but lets a wrapped message push the
    editor down a row — so a plain ``height`` must be declared and must be a length, not ``auto``.
    """
    body = _rule(sheet, ".cfg-yaml-status")
    height = re.search(r"(?<!min-)height:\s*([^;]+);", body)
    assert height, "`.cfg-yaml-status` declares no fixed `height`: the editor can reflow under the caret"
    value = height.group(1).strip()
    assert value not in ("auto", "min-content", "max-content", "fit-content") and value != "0", \
        f"`.cfg-yaml-status` height must be a fixed length; it is `{value}`"


def test_every_add_row_control_shape_is_pushed_into_the_right_hand_column(sheet):
    """An add row's switch sits in ONE right-hand column whatever SHAPE it is.

    Three shapes reach a row (``_tiles.html`` ``switch_control``): a one-click ``form``, a LINK to the
    item's own page (its block cannot pass that page's schema from its defaults alone), and the inert
    statement span. Pushing only the ``form`` over left every linked row drawing its switch right
    after the name — several rows of one list sat a whole column to the left of the others.
    """
    rule = re.search(
        r"\.st-add-item\s*>\s*\.st-swform\s*,\s*\.st-add-item\s*>\s*\.st-sw\s*\{([^}]*)\}", sheet)
    assert rule, "the add row aligns its control for the FORM shape only"
    assert "margin-left: auto" in rule.group(1), rule.group(1).strip()


# --------------------------------------- 7. the phone width: the rail as a drawer, at the root
#: The breakpoint this sheet already uses for its own narrow rules (`.cfg-plugin`, `.cfg-form`), so
#: the console gains no second word for "narrow".
NARROW = "@media (max-width: 760px) {"

#: ``--nav-h``: the brand row and the desktop bar. The tokens resolve to it at desktop.
NAV_H = 58

#: ``(selector, the tokenised declaration, the literal it replaces)`` for every height that used to
#: type the bar out by hand. At desktop ``--top-h`` is ``--nav-h`` and ``--rail-h`` is 0, so each one
#: must still compute to the shipped number it carried: 58 + 0 + 262 = 320, and so on.
REGION_HEIGHTS = (
    (".console.log-right .log-col .log", "calc(100vh - var(--top-h) - var(--rail-h) - 262px)", 320),
    (".log-card.expanded .log", "calc(100vh - var(--top-h) - var(--rail-h) - 242px)", 300),
    (".logs-page .log-card .log", "calc(100vh - var(--top-h) - var(--rail-h) - 202px)", 260),
    (".tbl", "calc(100vh - var(--top-h) - var(--rail-h) - 362px)", 420),
)


def _narrow(sheet: str, must: str) -> str:
    """The first ``@media (max-width: 760px)`` block that contains *must*, brace-matched."""
    start = 0
    while True:
        start = sheet.index(NARROW, start)
        depth, end = 0, len(sheet)
        for index, char in enumerate(sheet[start:], start):
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        else:
            raise AssertionError("the narrow block never closes")
        block = sheet[start:end]
        if must in block:
            return block
        start = end


def test_the_bar_height_tokens_are_declared_once_on_the_root(sheet):
    """``--top-h``/``--rail-h`` are geometry tokens declared ONCE, and the phone value is not one.

    The defect this pins is the reason the phone value is re-declared on ``body.shell``: a token set
    on ``html`` (or repeated on ``:root`` inside the narrower query) outranks the shell's own, so the
    drawer would be positioned against a bar that is not the bar. Two declarations, and neither of
    them on ``html``.
    """
    root = _rule(sheet, ":root")
    assert re.search(r"--top-h:\s*var\(--nav-h\)", root), \
        "`--top-h` is not `var(--nav-h)` on :root (the desktop bar's own height)"
    assert re.search(r"--rail-h:\s*0px", root), \
        "`--rail-h` is not 0px on :root (nothing in the rail's flow at desktop)"
    declarations = re.findall(r"--top-h\s*:", sheet)
    assert len(declarations) == 2, (
        f"`--top-h` is declared {len(declarations)}x — expected :root and the phone block's "
        "`body.shell` only")
    assert not re.search(r"html[^{]*\{[^}]*--top-h\s*:", sheet), \
        "`--top-h` is declared on `html`, which outranks the shell's own value inside the query"


def test_every_region_height_still_computes_to_its_shipped_desktop_value(sheet):
    """The tokenised offsets are the SAME numbers at desktop: the arithmetic, not the spelling."""
    for selector, expected, literal in REGION_HEIGHTS:
        declared = re.search(r"max-height:\s*([^;]+);", _rule(sheet, selector))
        assert declared, f"`{selector}` declares no max-height"
        value = declared.group(1).strip()
        assert value == expected, f"`{selector}` reads `{value}`, not `{expected}`"
        remainder = int(re.search(r"-\s*(\d+)px\)$", value).group(1))
        assert NAV_H + 0 + remainder == literal, (
            f"`{selector}` computes to {NAV_H + remainder}px; it shipped at {literal}px")


def test_the_language_menu_opens_below_the_whole_bar(sheet):
    """Both placements read ``--top-h``: on a phone the menu must clear the bar's second row."""
    plain = _rule(sheet, ".langmenu:popover-open")
    top = re.search(r"top:\s*([^;]+);", plain)
    assert top and top.group(1).strip() == "calc(var(--top-h) + 8px)", \
        f"the popover's fallback placement reads `{top.group(1).strip() if top else None}`"
    assert "anchor(bottom, calc(var(--top-h) + 8px))" in sheet, \
        "the anchored placement still reads `--nav-h` — it would open over the phone bar's row 2"


def test_the_phone_block_restates_the_frame_and_the_two_row_bar(sheet):
    """The one column, the wrapped bar and the five clusters' row order, all inside 760px."""
    block = _narrow(sheet, "body.shell")
    assert re.search(r"body\.shell\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)", block), \
        "the phone frame is still the two-column grid"
    assert re.search(r"body\.shell\s*\{[^}]*--top-h:\s*94px", block), \
        "the phone block does not restate the bar's height on `body.shell`"
    assert ".bar-break" in block and "flex: 0 0 100%" in block, "the bar states no row break"
    for cluster in (".crumb", "#status-pills", ".who", ".langpick", ".theme"):
        assert re.search(rf"{re.escape(cluster)}\s*\{{[^}}]*order:", block), \
            f"the phone bar places no `{cluster}`"


def test_the_phone_block_makes_the_rail_a_drawer(sheet):
    """Off canvas, hidden, over the page, from under the bar — and a dimmed page behind it."""
    block = _narrow(sheet, "body.shell")
    panel = re.search(r"body\.shell > \.side\s*\{([^}]*)\}", block)
    assert panel, "the phone block does not take the rail out of the flow"
    for declaration in ("position: fixed", "top: var(--top-h)", "bottom: 0", "left: 0",
                        "transform: translateX(-100%)", "visibility: hidden", "z-index: 21"):
        assert declaration in panel.group(1), f"the drawer's panel does not declare `{declaration}`"
    assert re.search(r"body\.shell\.side-open > \.side\s*\{[^}]*transform: none", block), \
        "no rule brings the panel back on screen"
    scrim = re.search(r"\.rail-scrim\s*\{([^}]*)\}", block)
    assert scrim, "the phone block draws no scrim"
    for declaration in ("display: block", "inset: var(--top-h) 0 0 0", "pointer-events: none",
                        "background: var(--scrim)"):
        assert declaration in scrim.group(1), f"the scrim does not declare `{declaration}`"
    assert "body.shell.side-open .rail-scrim" in block, "the scrim never follows the panel's state"


def test_a_banner_link_wears_the_banners_ink_not_the_generic_link_colour(sheet):
    """An advisory item that links takes the banner's own colour — it is part of the sentence.

    The console's generic ``a`` rule paints ``var(--link)``; inside the amber advisory box that read as
    a stray blue link. The banner's tone states the item's text colour (``--text``/``--text-2``), so the
    link inherits it, is not underlined at rest, and underlines on hover and on keyboard focus. It also
    may shrink inside the item's row, so the rest of the sentence does not wrap onto a line of its own.
    """
    # the generic link colour is still the sheet's link ink — the distinction below is real
    assert re.search(r"color:\s*var\(--link\)", _rule(sheet, "a")), \
        "the sheet's generic `a` rule no longer paints `var(--link)`"
    body = _rule(sheet, ".banner a")
    assert "color: inherit" in body, f"a banner link does not take the banner's ink: {body.strip()}"
    assert "var(--link)" not in body, "a banner link is painted the generic link colour"
    assert "text-decoration: none" in body, "a banner link is underlined at rest"
    assert "min-width: 0" in body and "flex: 0 1 auto" in body, \
        "a banner link cannot shrink inside its item's row"
    states = re.search(_selector_pattern(".banner a:hover, .banner a:focus-visible")
                       + r"\s*\{([^}]*)\}", sheet)
    assert states, "a banner link neither underlines on hover nor on keyboard focus"
    assert "text-decoration: underline" in states.group(1)


def test_a_phone_table_takes_its_natural_width_and_the_trail_keeps_wrapping(sheet):
    """At the phone width the table stops giving up its columns; the trail's sentence still wraps.

    ``table`` is ``width: 100%``, so in a 402px card every column is squeezed and a mission name wraps
    to three lines. The phone block gives the table its natural width and lets ``.tbl`` — already
    ``overflow: auto`` — carry the scroll. The ONE exception is the audit trail, whose Event cell is a
    sentence bounded at 500 characters: at its natural width one entry would be a 3,000px line to read
    by panning, so that table keeps its shipped ``width: 100%`` and wraps, with ``td.when`` /
    ``.col-node`` / ``.col-actor`` holding the three token columns beside it on one line.

    Both declarations are asserted INSIDE the query and nowhere else: written outside it they would
    re-lay-out the 1440 and 900 pages the same measurement pins.
    """
    block = _narrow(sheet, ".tbl table")
    natural = re.search(r"\.tbl table\s*\{([^}]*)\}", block)
    assert natural, "the phone block declares no `.tbl table` rule"
    assert re.search(r"min-width:\s*max-content", natural.group(1)), (
        f"`.tbl table` is `{natural.group(1).strip()}` — the columns still give up their width")
    trail = re.search(r"\.tbl table:has\(td\.col-node\)\s*\{([^}]*)\}", block)
    assert trail, "the phone block exempts no prose table: the trail's Event would be one 3,000px line"
    assert re.search(r"min-width:\s*auto", trail.group(1)), (
        f"the trail exemption is `{trail.group(1).strip()}` — it does not restore the shipped width")
    # and the two declarations live in the query only
    assert len(re.findall(r"\.tbl table\s*\{", sheet)) == 1, \
        "`.tbl table` is declared outside the phone block too — the desktop tables change with it"
    assert len(re.findall(r"min-width:\s*max-content", sheet)) == 1, \
        "`min-width: max-content` is declared outside the phone block"


def test_the_phone_block_adds_no_second_no_wrap_behaviour_to_a_cell(sheet):
    """The breakpoint names no ``white-space`` on a table, a cell or a header.

    The sheet already decides which columns may not wrap — ``td.when`` / ``th.when`` and
    ``td.col-node`` / ``td.col-actor`` / their ``th`` twins, all above the breakpoint. A second
    no-wrap declaration inside the query would be a competing answer to the same question, and the
    natural width the block gives the table is what makes those columns one line without one.
    """
    block = _narrow(sheet, ".tbl table")
    for selector, body in re.findall(r"([^{}]+)\{([^}]*)\}", block):
        if re.search(r"(^|[\s,>])(table|td|th)\b", selector):
            assert "white-space" not in body, (
                f"`{selector.strip()}` declares a white-space inside the phone block: {body.strip()}")


def test_the_drawer_furniture_is_inert_above_the_breakpoint(sheet):
    """The three elements the drawer adds are `display: none`, declared BEFORE the media block.

    The order is the mechanism: a `display: none` written AFTER the query would tie with the block's
    own rule and win by source order, hiding the control inside the phone layout too.
    """
    block_at = sheet.index(_narrow(sheet, "body.shell"))
    for selector in (".rail-toggle", ".bar-break", ".rail-scrim"):
        rule = re.search(_selector_pattern(selector) + r"\s*\{([^}]*)\}", sheet)
        assert rule, f"the sheet declares no `{selector}` rule"
        assert "display: none" in rule.group(1), f"`{selector}` is not inert above the breakpoint"
        assert rule.start() < block_at, (
            f"`{selector}` is declared after the phone block — its `display: none` would win inside "
            "the query and hide the control at 430px")
