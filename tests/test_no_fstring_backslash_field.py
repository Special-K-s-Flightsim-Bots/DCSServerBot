"""No f-string may put a backslash inside a ``{...}`` replacement field.

PEP 701 (3.12) lifted the ban; before it, a backslash anywhere in the expression part - including
inside a nested string literal - is a hard ``SyntaxError``::

    f"{' \u2014 '.join(segments)}"      # SyntaxError on <= 3.11

``ast.parse(..., feature_version=(3, 11))`` does not model that relaxation, so this check reads the
source text: a brace-aware walk that finds the f-string literals, follows the brace depth of each
replacement field and reports every backslash found inside one. Statements, comments and plain
string literals are skipped by the same walk, so no file needs an allow-list entry.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SKIP_PARTS = {".venv", "venv", "site-packages", ".git", "node_modules", "build", "dist"}
QUOTES = "'\""
# a valid string prefix is at most two letters: one of rf/fr/rb/br, or a single r, u, f or b
_PREFIX = re.compile(r"(?i)(?:rf|fr|rb|br|[rubf])?$")


def _literal_end(source: str, start: int, delimiter: str) -> int:
    """Index just past the single- or triple-quoted literal opening at *start*."""
    index = start + len(delimiter)
    length = len(source)
    while index < length:
        char = source[index]
        if char == "\\":
            index += 2
            continue
        if source.startswith(delimiter, index):
            return index + len(delimiter)
        if len(delimiter) == 1 and char == "\n":
            return index
        index += 1
    return length


def _opens_fstring(source: str, quote_at: int) -> bool:
    """True when the quote at *quote_at* opens an f-string, i.e. its prefix carries ``f``."""
    index = quote_at - 1
    while index >= 0 and source[index].isalpha():
        index -= 1
    prefix = source[index + 1:quote_at]
    if not prefix or not _PREFIX.match(prefix):
        return False
    return "f" in prefix.lower()


def _snippet(source: str, index: int, width: int = 100) -> str:
    """The stripped source line holding *index*, cut at *width* characters."""
    line_start = source.rfind("\n", 0, index) + 1
    line_end = source.find("\n", index)
    if line_end < 0:
        line_end = len(source)
    text = source[line_start:line_end].strip()
    return text if len(text) <= width else text[:width] + "..."


def _line_of(source: str, index: int) -> int:
    return source.count("\n", 0, index) + 1


def _walk_fstring(source: str, quote_at: int, delimiter: str,
                  findings: list[tuple[int, str]]) -> int:
    """Record a finding per field holding a backslash; return the index after the f-string."""
    index = quote_at + len(delimiter)
    length = len(source)
    depth = 0
    flagged = False
    while index < length:
        char = source[index]
        if depth == 0:
            if char == "\\":
                # a backslash escapes a quote; it does NOT hide a brace, so ``\{{`` is a literal
                # backslash followed by an escaped brace
                following = source[index + 1:index + 2]
                index += 2 if following in (delimiter[0], "\\") else 1
                continue
            if source.startswith("{{", index) or source.startswith("}}", index):
                index += 2
                continue
            if char == "{":
                depth = 1
                flagged = False
                index += 1
                continue
            if source.startswith(delimiter, index):
                return index + len(delimiter)
            if len(delimiter) == 1 and char == "\n":
                return index
            index += 1
            continue
        # inside a replacement field: every backslash here is a SyntaxError before 3.12
        if char == "\\":
            if not flagged:
                findings.append((_line_of(source, index), _snippet(source, index)))
                flagged = True
            index += 2
            continue
        if char in QUOTES:
            nested = char * 3 if source.startswith(char * 3, index) else char
            end = _literal_end(source, index, nested)
            if not flagged and "\\" in source[index:end]:
                offset = source.index("\\", index, end)
                findings.append((_line_of(source, offset), _snippet(source, offset)))
                flagged = True
            index = end
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        index += 1
    return length


def fstring_backslash_fields(source: str) -> list[tuple[int, str]]:
    """(line, snippet) for every f-string replacement field in *source* holding a backslash."""
    findings: list[tuple[int, str]] = []
    index = 0
    length = len(source)
    while index < length:
        char = source[index]
        if char == "#":
            newline = source.find("\n", index)
            index = length if newline < 0 else newline + 1
            continue
        if char in QUOTES:
            delimiter = char * 3 if source.startswith(char * 3, index) else char
            if _opens_fstring(source, index):
                index = _walk_fstring(source, index, delimiter, findings)
            else:
                index = _literal_end(source, index, delimiter)
            continue
        index += 1
    return findings


def _python_files():
    for path in sorted(REPO.rglob("*.py")):
        if SKIP_PARTS & set(path.parts):
            continue
        yield path


def test_the_detector_notices_the_construct():
    """Positive control: without this, a broken detector would look like a clean tree forever."""
    offending = "        return f\"{' \\u2014 '.join(segments)}\\nDo this: {action}\"\n"
    found = fstring_backslash_fields(offending)
    assert found, "the detector failed to flag a known offender"
    assert found[0][0] == 1


def test_the_detector_notices_a_backslash_in_a_nested_literal():
    """The hoisted form is legal; the same escape left inside the braces is not."""
    offending = "        return f\"{' '.join(['a\\nb'])}\"\n"
    assert fstring_backslash_fields(offending), "a nested literal's escape was not flagged"


# ... and must stay quiet on the legal neighbours, or the pin is just noise.
LEGAL = (
    "        body = \" \\u2014 \".join(segments)\n"
    "        return f\"{body}\\nDo this: {action}\"\n"       # hoisted: escape in the TEXT only
    "        line = f\"{x['key']} {value!r:>10}\"\n"          # nested literal, no backslash
    "        text = \"a\\nb\"\n"                             # plain literal, never an f-string
    "        rows = f\"{ {k: v for k, v in d.items()} }\"\n"  # dict literal inside the field
    "        pat = re.compile(rf'^\\s*{name}\\s*=\\s*\\{{?\\s*$')\n"  # escaped brace after a backslash
    "        # f\"{'\\n'.join(x)}\" is the pattern this pin refuses\n"
)


def test_the_detector_ignores_the_legal_neighbours():
    assert not fstring_backslash_fields(LEGAL), "the detector flags legal f-strings"


def test_no_fstring_puts_a_backslash_inside_a_replacement_field():
    offenders = [
        (path.relative_to(REPO), line, snippet)
        for path in _python_files()
        for line, snippet in fstring_backslash_fields(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, (
        "these f-strings put a backslash inside {...}, which is a SyntaxError before Python 3.12 "
        "(hoist the expression into a variable):\n"
        + "\n".join(f"  {path}:{line} {snippet}" for path, line, snippet in offenders))
