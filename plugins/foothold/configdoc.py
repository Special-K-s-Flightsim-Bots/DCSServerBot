"""Document model and byte-preserving edit API for a Foothold ``Config.lua``.

Pure standard library, no ``core`` imports. The module parses the Lua config text into
header stamps, section headers, top-level settings and table rows, and returns new text
from edits while leaving every untouched byte (including the file's own EOL) identical.
"""

from __future__ import annotations

import re
import threading
from bisect import bisect_left
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from . import guimetadata

EOL_LF = "\n"
EOL_CRLF = "\r\n"
INTERNAL_SETTINGS = frozenset({"AIOnlyAircraft", "FootholdConfigLoadedOk"})

#: ``-- @gui`` attributes with a structured parser. Every other attribute is kept in
#: :attr:`GuiAttributes.raw` and reported by :attr:`GuiAttributes.unknown`.
KNOWN_ATTRIBUTES = frozenset({
    "label", "editor", "validValues", "visibleWhen", "disabledWhen", "disabledValue",
    "requiredValues", "requiredSet", "requiredSets", "linkedSetting", "linkedKeys",
    "installPolicy", "untickRowsWhen", "choiceDefaultWhen", "tupleChoices", "rowLabel",
    "confirmSetRowsByEra", "fields", "min", "max", "step", "testing",
    "timePreview", "timePreviewRed", "timePreviewBlue", "timePreviewSharedWhen",
})

_SECTION_BAR_RE = re.compile(r"^--\s*=+\s*$")
_SECTION_NAME_RE = re.compile(r"^--\s*(.+?)\s*$")
_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)")
_STAMP_RE = re.compile(
    r"^--\s*Foothold\s+(release|mission version|map)\s*:\s*(.+?)\s*$"
)
_GUI_LINE_RE = re.compile(r"^\s*--\s*@gui\b")
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_COMMENTED_ITEM_RE = re.compile(
    r'^(?P<indent>\s*)--\s*(?P<literal>"(?:[^"\\]|\\.)*")\s*,?\s*(?P<comment>--.*)?$'
)


class FootholdConfigError(ValueError):
    """Base error raised by the Foothold config document module."""


class LuaSyntaxError(FootholdConfigError):
    """The patched Lua text did not compile."""


class UnsupportedEditError(FootholdConfigError):
    """The requested edit cannot be applied byte-safely to this document."""


@dataclass(frozen=True)
class SyntaxResult:
    ok: bool
    error: str | None = None
    mechanism: str = "lupa.lua51"


@dataclass(frozen=True)
class Choice:
    display: str
    literal: str


@dataclass(frozen=True)
class FieldSpec:
    name: str
    label: str
    type: str


@dataclass(frozen=True)
class Condition:
    key: str
    values: tuple[str, ...]
    alternatives: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.alternatives and self.key:
            object.__setattr__(self, "alternatives", (self.key,))


@dataclass(frozen=True)
class LinkedKey:
    setting: str
    row_key: str


@dataclass(frozen=True)
class UntickRule:
    key: str
    literal: str
    rows: tuple[str, ...]


@dataclass(frozen=True)
class TupleChoice:
    index: int
    setting: str
    sources: tuple[str, ...]


def _unescape_gui(value: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(value):
        char = value[i]
        if char == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            if nxt in ('"', "\\"):
                out.append(nxt)
                i += 2
                continue
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
        out.append(char)
        i += 1
    return "".join(out)


def parse_gui_line(line: str) -> dict[str, str]:
    """Parse one ``-- @gui key="value" ...`` line into its raw attribute mapping."""
    body = re.sub(r"^\s*--\s*@gui\b", "", line)
    attrs: dict[str, str] = {}
    position = 0
    length = len(body)
    while position < length:
        while position < length and body[position].isspace():
            position += 1
        match = _NAME_RE.match(body, position)
        if not match:
            position += 1
            continue
        name = match.group(0)
        position = match.end()
        while position < length and body[position].isspace():
            position += 1
        if position >= length or body[position] != "=":
            continue
        position += 1
        while position < length and body[position].isspace():
            position += 1
        if position < length and body[position] == '"':
            position += 1
            start = position
            while position < length:
                if body[position] == "\\":
                    position += 2
                    continue
                if body[position] == '"':
                    break
                position += 1
            raw = body[start:position]
            if position < length and body[position] == '"':
                position += 1
            attrs[name] = _unescape_gui(raw)
        else:
            start = position
            while position < length and not body[position].isspace():
                position += 1
            attrs[name] = body[start:position]
    return attrs


class GuiAttributes:
    """Raw ``@gui`` attributes plus structured accessors for the known ones."""

    def __init__(self, raw: Mapping[str, str] | None = None):
        self.raw: dict[str, str] = dict(raw or {})

    def __bool__(self) -> bool:
        return bool(self.raw)

    def __contains__(self, name: str) -> bool:
        return name in self.raw

    def __getitem__(self, name: str) -> str:
        return self.raw[name]

    def get(self, name: str, default: str | None = None) -> str | None:
        return self.raw.get(name, default)

    def keys(self) -> Iterable[str]:
        return self.raw.keys()

    def items(self) -> Iterable[tuple[str, str]]:
        return self.raw.items()

    @property
    def unknown(self) -> dict[str, str]:
        return {k: v for k, v in self.raw.items() if k not in KNOWN_ATTRIBUTES}

    @property
    def label(self) -> str | None:
        return self.raw.get("label")

    @property
    def editor(self) -> str | None:
        return self.raw.get("editor")

    @property
    def disabled_value(self) -> str | None:
        return self.raw.get("disabledValue")

    @property
    def testing(self) -> bool:
        return self.raw.get("testing", "").casefold() == "true"

    @property
    def linked_setting(self) -> str | None:
        return self.raw.get("linkedSetting")

    @property
    def install_policy(self) -> str | None:
        return self.raw.get("installPolicy")

    @property
    def row_label(self) -> str | None:
        return self.raw.get("rowLabel")

    @property
    def confirm_set_rows_by_era(self) -> str | None:
        return self.raw.get("confirmSetRowsByEra")

    @property
    def valid_values(self) -> list[Choice]:
        value = self.raw.get("validValues")
        if not value:
            return []
        choices: list[Choice] = []
        for part in value.split("|"):
            part = part.strip()
            if not part:
                continue
            if "=" in part:
                display, literal = part.split("=", 1)
                choices.append(Choice(display.strip(), literal.strip()))
            else:
                choices.append(Choice(part, part))
        return choices

    @property
    def fields(self) -> list[FieldSpec]:
        value = self.raw.get("fields")
        if not value:
            return []
        specs: list[FieldSpec] = []
        for part in value.split("|"):
            part = part.strip()
            if not part:
                continue
            pieces = part.split(":", 3)
            if len(pieces) < 3:
                continue
            name, label, kind = (piece.strip() for piece in pieces[:3])
            if name.startswith("self."):
                name = name[len("self."):]
            kind = kind.split(":", 1)[0].strip()
            if name:
                specs.append(FieldSpec(name, label or name, kind or "string"))
        return specs

    @property
    def field_map(self) -> dict[str, FieldSpec]:
        return {spec.name: spec for spec in self.fields}

    @property
    def required_values(self) -> list[str]:
        return _split_pipe(self.raw.get("requiredValues"))

    @property
    def required_set(self) -> str | None:
        return self.raw.get("requiredSet")

    @property
    def required_sets(self) -> list[str]:
        return _split_pipe(self.raw.get("requiredSets"))

    @property
    def linked_keys(self) -> list[LinkedKey]:
        raw = self.raw.get("linkedKeys")
        if not raw:
            return []
        result: list[LinkedKey] = []
        for part in raw.split(";"):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                setting, row_key = part.split(":", 1)
                result.append(LinkedKey(setting.strip(), row_key.strip()))
            else:
                result.append(LinkedKey(part, ""))
        return result

    @property
    def untick_rows_when(self) -> list[UntickRule]:
        raw = self.raw.get("untickRowsWhen")
        if not raw:
            return []
        rules: list[UntickRule] = []
        for part in raw.split(";"):
            part = part.strip()
            if not part:
                continue
            pieces = part.split(":", 2)
            if len(pieces) != 3:
                continue
            key, literal, rows = (piece.strip() for piece in pieces)
            rules.append(UntickRule(key, literal, tuple(
                row for row in (r.strip() for r in rows.split("|")) if row
            )))
        return rules

    @property
    def choice_default_when(self) -> Condition | None:
        parsed = self.conditions("choiceDefaultWhen")
        return parsed[0] if parsed else None

    @property
    def tuple_choices(self) -> list[TupleChoice]:
        raw = self.raw.get("tupleChoices")
        if not raw:
            return []
        result: list[TupleChoice] = []
        for part in raw.split("|"):
            part = part.strip()
            if not part:
                continue
            pieces = part.split(":", 2)
            if len(pieces) != 3:
                continue
            index_text, setting, sources = pieces
            try:
                index = int(index_text.strip())
            except ValueError:
                continue
            result.append(TupleChoice(
                index,
                setting.strip(),
                tuple(s.strip() for s in sources.split(",") if s.strip()),
            ))
        return result

    @property
    def min(self) -> float | None:
        return _as_float(self.raw.get("min"))

    @property
    def max(self) -> float | None:
        return _as_float(self.raw.get("max"))

    @property
    def step(self) -> float | None:
        return _as_float(self.raw.get("step"))

    @property
    def visible_when(self) -> list[Condition]:
        return self.conditions("visibleWhen")

    @property
    def disabled_when(self) -> list[Condition]:
        return self.conditions("disabledWhen")

    def conditions(self, attribute: str) -> list[Condition]:
        raw = self.raw.get(attribute)
        if not raw:
            return []
        result: list[Condition] = []
        for part in raw.split(";"):
            part = part.strip()
            if not part:
                continue
            if ":" in part:
                key_part, values = part.split(":", 1)
                alternatives = _split_pipe(key_part)
                result.append(Condition(
                    alternatives[0] if alternatives else key_part.strip(),
                    tuple(v.strip() for v in values.split("|") if v.strip()),
                    tuple(alternatives),
                ))
            else:
                alternatives = _split_pipe(part)
                result.append(Condition(
                    alternatives[0] if alternatives else part,
                    (),
                    tuple(alternatives),
                ))
        return result

    def __repr__(self) -> str:
        return f"GuiAttributes({self.raw!r})"


def _split_pipe(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split("|") if part.strip()]


def _as_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _merge_gui_attributes(lines: Iterable[str]) -> GuiAttributes:
    raw: dict[str, str] = {}
    for line in lines:
        if _GUI_LINE_RE.match(line):
            raw.update(parse_gui_line(line))
    return GuiAttributes(raw)


@dataclass
class FieldCell:
    name: str
    label: str
    type: str
    value: Any
    value_raw: str
    value_start: int
    value_end: int

    def accepts(self, other: FieldCell) -> bool:
        # A field spec can declare a number even when the file contains a string.
        return (self.type == other.type and
                type(other.value) in {"number": (int, float), "boolean": (bool,), "string": (str,)}.get(self.type, ()))


@dataclass
class Row:
    index: int
    key: Any
    key_kind: str
    raw_key: str
    line: int
    end_line: int
    value: Any
    value_type: str
    value_raw: str
    key_start: int
    value_start: int
    value_end: int
    comment: str | None = None
    label: str | None = None
    comments: list[str] = field(default_factory=list)
    comment_start_line: int | None = None
    gui: GuiAttributes = field(default_factory=GuiAttributes)
    cells: dict[str, FieldCell] = field(default_factory=dict)

    @property
    def raw_fallback(self) -> bool:
        return self.value_type == "raw"


@dataclass
class Table:
    kind: str
    rows: list[Row]
    open_line: int
    close_line: int

    def row(self, key: Any) -> Row:
        for row in self.rows:
            if row.key == key:
                return row
        raise KeyError(key)


@dataclass
class StringListItem:
    """One entry of a string-list table, either active or commented out."""

    value: str
    line: int
    indent: str
    value_start: int
    value_end: int
    active: bool
    comment: str | None = None


@dataclass
class StringListTable:
    """Active items plus commented-out items of a string-list table."""

    active: list[StringListItem]
    commented: list[StringListItem]

    def find(self, value: str, *, active: bool) -> StringListItem | None:
        items = self.active if active else self.commented
        for item in items:
            if item.value == value:
                return item
        return None


@dataclass
class Setting:
    key: str
    line: int
    end_line: int
    section: str | None
    value_type: str
    value: Any
    raw_value: str
    value_start: int
    value_end: int
    inline_comment: str | None
    comments: list[str]
    comment_start_line: int | None
    gui: GuiAttributes
    table: Table | None
    string_list: StringListTable | None = None

    @property
    def raw_fallback(self) -> bool:
        return self.value_type == "raw"

    @property
    def label(self) -> str | None:
        return self.gui.label

    @property
    def rows(self) -> list[Row]:
        return self.table.rows if self.table else []

    @property
    def children(self) -> list["Setting"]:
        if not self.table:
            return []
        return [self.child(row.key) for row in self.table.rows]

    def child(self, name: Any) -> "Setting":
        if not self.table:
            raise UnsupportedEditError(f"{self.key!r} is not a table setting")
        row = self.table.row(name)
        return Setting(
            key=f"{self.key}.{name}",
            line=row.line,
            end_line=row.end_line,
            section=self.section,
            value_type=row.value_type,
            value=row.value,
            raw_value=row.value_raw,
            value_start=row.value_start,
            value_end=row.value_end,
            inline_comment=row.comment,
            comments=row.comments,
            comment_start_line=row.comment_start_line,
            gui=row.gui,
            table=None,
            string_list=None,
        )

    @property
    def effective_choices(self) -> list[Choice]:
        """Choice list for the setting: metadata override, then ``@gui validValues``, then derived.

        Derived choices follow the Manager order: a boolean setting only takes its keyed known
        choices; any other setting takes scoped known choices, else the description heuristic
        merged with its keyed known choices.
        """
        names = guimetadata.choices_for(self.key)
        if names:
            if self.value_type == "string":
                return [Choice(name, _lua_quote(name)) for name in names]
            return [Choice(name, name) for name in names]
        if self.gui.valid_values:
            return self.gui.valid_values
        if self.value_type == "boolean":
            return _known_choices(guimetadata.known_for(self.key))
        scoped = guimetadata.scoped_known_for(self.key)
        if scoped:
            return _known_choices(scoped)
        choices = _known_choices(guimetadata.known_for(self.key))
        for choice in _prose_choices(self):
            if not any(existing.display.casefold() == choice.display.casefold()
                       for existing in choices):
                choices.append(choice)
        return choices

    @property
    def flatten_as_entries(self) -> bool:
        """True when the record table is rendered as one field per child."""
        if not self.table or not self.table.rows:
            return False
        rows = self.table.rows
        if self.gui.get("layout") == "fields" and all(
                row.value_type == "string" for row in rows):
            return True
        for row in rows:
            if row.gui.get("controlType") == "multiline":
                return True
            if row.value_type == "string" and _is_long_bracket_string(row.value_raw):
                return True
        return False


@dataclass
class Section:
    name: str
    header_line: int
    start_line: int
    end_line: int
    keys: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class NestedNumber:
    path: tuple
    value: int | float
    start: int
    end: int


@dataclass(frozen=True)
class DefaultValue:
    section: str
    label: str
    current: str
    default: str
    start: int
    end: int


@dataclass(frozen=True)
class Stamp:
    name: str
    label: str
    value: str
    line: int


class _Token:
    __slots__ = ("kind", "value", "start", "end", "line")

    def __init__(self, kind: str, value: str, start: int, end: int, line: int):
        self.kind = kind
        self.value = value
        self.start = start
        self.end = end
        self.line = line

    def __repr__(self) -> str:
        return f"_Token({self.kind!r}, {self.value!r}, line={self.line})"


@dataclass
class _Field:
    key: Any
    key_kind: str
    raw_key: str
    value: Any
    value_type: str
    raw_value: str
    key_start: int
    value_start: int
    value_end: int
    start_line: int
    end_line: int
    comment: str | None
    # token range of the value when it is a table literal, else None
    value_tokens: tuple[int, int] | None = None


def _split_lines(text: str) -> list[str]:
    if not text:
        return []
    parts = text.split("\n")
    lines: list[str] = []
    for index, part in enumerate(parts):
        if index < len(parts) - 1:
            lines.append(part + "\n")
        elif part:
            lines.append(part)
    return lines


def _line_body(line: str) -> str:
    if line.endswith("\n"):
        line = line[:-1]
    if line.endswith("\r"):
        line = line[:-1]
    return line


def _attached_comments(lines: list[str], line_index: int) -> tuple[list[str], int | None]:
    collected: list[str] = []
    k = line_index - 1
    while k >= 0:
        body = _line_body(lines[k]).strip()
        if not body.startswith("--"):
            break
        if _SECTION_BAR_RE.match(body):
            break
        collected.append(body)
        k -= 1
    if not collected:
        return [], None
    collected.reverse()
    return collected, k + 1


def _long_bracket_level(text: str, index: int) -> int | None:
    if index >= len(text) or text[index] != "[":
        return None
    j = index + 1
    while j < len(text) and text[j] == "=":
        j += 1
    if j < len(text) and text[j] == "[":
        return j - index - 1
    return None


def _is_long_bracket_string(raw: str) -> bool:
    return _long_bracket_level(raw, 0) is not None


def _scan_long_bracket(text: str, index: int, level: int) -> int:
    close = "]" + ("=" * level) + "]"
    found = text.find(close, index + level + 2)
    if found == -1:
        return len(text)
    return found + len(close)


def _tokenize(text: str) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    n = len(text)
    line = 0
    number_re = re.compile(r"0[xX][0-9A-Fa-f]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
    while i < n:
        char = text[i]
        if char in " \t\r\f\v":
            i += 1
            continue
        if char == "\n":
            tokens.append(_Token("NEWLINE", "\n", i, i + 1, line))
            line += 1
            i += 1
            continue
        if char == "-" and i + 1 < n and text[i + 1] == "-":
            start = i
            i += 2
            level = _long_bracket_level(text, i)
            if level is not None:
                end = _scan_long_bracket(text, i, level)
                value = text[start:end]
                tokens.append(_Token("COMMENT", value[2:], start, end, line))
                line += value.count("\n")
                i = end
            else:
                j = i
                while j < n and text[j] not in "\r\n":
                    j += 1
                tokens.append(_Token("COMMENT", text[i:j], start, j, line))
                i = j
            continue
        if char in "\"'":
            start = i
            quote = char
            i += 1
            while i < n:
                c = text[i]
                if c == "\\":
                    i += 2
                    continue
                if c == quote:
                    i += 1
                    break
                if c == "\n":
                    break
                i += 1
            tokens.append(_Token("STRING", text[start:i], start, i, line))
            continue
        if char == "[":
            level = _long_bracket_level(text, i)
            if level is not None:
                start = i
                end = _scan_long_bracket(text, i, level)
                value = text[start:end]
                tokens.append(_Token("STRING", value, start, end, line))
                line += value.count("\n")
                i = end
                continue
            tokens.append(_Token("[", "[", i, i + 1, line))
            i += 1
            continue
        if char in "0123456789" or (char == "." and i + 1 < n and text[i + 1] in "0123456789"):
            match = number_re.match(text, i)
            raw = match.group(0)
            tokens.append(_Token("NUMBER", raw, i, i + len(raw), line))
            i += len(raw)
            continue
        if char.isascii() and (char.isalpha() or char == "_"):
            match = _NAME_RE.match(text, i)
            raw = match.group(0)
            tokens.append(_Token("NAME", raw, i, i + len(raw), line))
            i += len(raw)
            continue
        pair = text[i:i + 2]
        if pair in ("==", "~=", "<=", ">=", ".."):
            tokens.append(_Token(pair, pair, i, i + 2, line))
            i += 2
            continue
        tokens.append(_Token(char, char, i, i + 1, line))
        i += 1
    return tokens


def _match_brace(tokens: list[_Token], open_index: int, limit: int) -> int | None:
    depth = 0
    for index in range(open_index, limit):
        kind = tokens[index].kind
        if kind == "{":
            depth += 1
        elif kind == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


def _next_sig(tokens: list[_Token], start: int, limit: int) -> int:
    index = start
    while index < limit and tokens[index].kind in ("NEWLINE", "COMMENT"):
        index += 1
    return index


def _decode_short_string(raw: str) -> str:
    body = raw[1:-1] if len(raw) >= 2 and raw[-1] == raw[0] else raw[1:]
    out: list[str] = []
    i = 0
    escapes = {
        "n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "'": "'",
        "a": "\a", "b": "\b", "f": "\f", "v": "\v",
    }
    while i < len(body):
        char = body[i]
        if char != "\\":
            out.append(char)
            i += 1
            continue
        i += 1
        if i >= len(body):
            break
        esc = body[i]
        i += 1
        if esc in escapes:
            out.append(escapes[esc])
        elif esc == "x" and i + 2 <= len(body):
            try:
                out.append(chr(int(body[i:i + 2], 16)))
                i += 2
            except ValueError:
                out.append("x")
        elif esc.isdigit():
            digits = esc
            while i < len(body) and len(digits) < 3 and body[i].isdigit():
                digits += body[i]
                i += 1
            try:
                out.append(chr(int(digits)))
            except (ValueError, OverflowError):
                out.append(digits)
        elif esc == "z":
            while i < len(body) and body[i].isspace():
                i += 1
        elif esc == "\n":
            out.append("\n")
        else:
            out.append(esc)
    return "".join(out)


def _decode_long_string(raw: str) -> str:
    level = _long_bracket_level(raw, 0)
    if level is None:
        return raw
    opener = 2 + level
    closer = 2 + level
    content = raw[opener:len(raw) - closer] if len(raw) >= opener + closer else ""
    # Lua 5.1 folds physical newlines in long strings and skips one after the opener.
    return re.sub(r"\r\n|\n\r|\r", "\n", content).removeprefix("\n")


def _decode_string(raw: str) -> str:
    if raw.startswith("["):
        return _decode_long_string(raw)
    return _decode_short_string(raw)


def _number_value(raw: str) -> int | float:
    if raw.lower().startswith("0x"):
        return int(raw, 16)
    if any(char in raw for char in ".eE"):
        return float(raw)
    return int(raw)


class _ParseError(Exception):
    pass


def _literal_python(token: _Token) -> tuple[Any, str]:
    if token.kind == "STRING":
        return _decode_string(token.value), "string"
    if token.kind == "NUMBER":
        return _number_value(token.value), "number"
    if token.kind == "NAME":
        if token.value == "true":
            return True, "boolean"
        if token.value == "false":
            return False, "boolean"
        if token.value == "nil":
            return None, "nil"
    raise _ParseError(token.kind)


def _parse_literal_tokens(
    tokens: list[_Token], start: int, end: int, text: str
) -> tuple[Any, str]:
    if start > end:
        raise _ParseError("empty")
    first = tokens[start]
    last = tokens[end]
    if first.kind == "{" and last.kind == "}" and _match_brace(tokens, start, end + 1) == end:
        fields = _parse_table_fields(tokens, start, end, text)
        return _fields_to_python(fields), "table"
    if start == end:
        return _literal_python(first)
    if first.kind == "-" and start + 1 == end and last.kind == "NUMBER":
        return -_number_value(last.value), "number"
    raise _ParseError("not a literal")


def _fields_to_python(fields: list[_Field]) -> Any:
    if not fields:
        return {}
    if all(item.key is None for item in fields):
        return [item.value for item in fields]
    result: dict[Any, Any] = {}
    next_index = 1
    for item in fields:
        if item.key is None:
            while next_index in result:
                next_index += 1
            result[next_index] = item.value
            next_index += 1
        else:
            result[item.key] = item.value
    return result


def _scan_expression_end(tokens: list[_Token], start: int, limit: int) -> int:
    depth = 0
    last = start
    for index in range(start, limit):
        kind = tokens[index].kind
        if kind in ("{", "(", "["):
            depth += 1
        elif kind in ("}", ")", "]"):
            if depth == 0:
                return max(last, start)
            depth -= 1
        if depth == 0 and kind in (",", ";", "NEWLINE", "COMMENT"):
            return max(last, start)
        last = index
    return max(last, start)


def _parse_table_fields(
    tokens: list[_Token], open_index: int, close_index: int, text: str
) -> list[_Field]:
    fields: list[_Field] = []
    k = open_index + 1
    while k < close_index:
        while k < close_index and tokens[k].kind in ("NEWLINE", "COMMENT", ",", ";"):
            k += 1
        if k >= close_index:
            break
        start_tok = tokens[k]
        key: Any = None
        key_kind = "array"
        raw_key = ""
        val_k = k
        if start_tok.kind == "[":
            m = k + 1
            while m < close_index and tokens[m].kind != "]":
                m += 1
            if m >= close_index:
                break
            inner_start = _next_sig(tokens, k + 1, m)
            inner_end = m - 1
            try:
                key, key_type = _parse_literal_tokens(tokens, inner_start, inner_end, text)
            except _ParseError:
                key = text[tokens[k + 1].start:tokens[m - 1].end] if m > k + 1 else ""
                key_type = "raw"
            if key_type == "string":
                key_kind = "bracket_string"
            elif key_type == "number":
                key_kind = "bracket_number"
            else:
                key_kind = "bracket_other"
            raw_key = text[start_tok.start:tokens[m].end]
            e = _next_sig(tokens, m + 1, close_index)
            if e >= close_index or tokens[e].kind != "=":
                k = _advance_to_line_end(tokens, m + 1, close_index)
                continue
            val_k = _next_sig(tokens, e + 1, close_index)
            if val_k >= close_index:
                break
        elif start_tok.kind == "NAME":
            nxt = _next_sig(tokens, k + 1, close_index)
            if (nxt < close_index and tokens[nxt].kind == "="
                    and not (nxt + 1 < close_index and tokens[nxt + 1].kind == "=")):
                key = start_tok.value
                key_kind = "identifier"
                raw_key = start_tok.value
                val_k = _next_sig(tokens, nxt + 1, close_index)
                if val_k >= close_index:
                    break
            else:
                val_k = k
        else:
            val_k = k

        value_tok_start = tokens[val_k]
        value_tokens: tuple[int, int] | None = None
        if value_tok_start.kind == "{":
            match = _match_brace(tokens, val_k, close_index)
            if match is None:
                end_i = close_index - 1
                value_type = "raw"
                value = None
            else:
                end_i = match
                value_tokens = (val_k, match)
                try:
                    value, value_type = _parse_literal_tokens(tokens, val_k, match, text)
                except _ParseError:
                    value, value_type = None, "raw"
            after = end_i + 1
        else:
            end_i = val_k
            if value_tok_start.kind == "-" and val_k + 1 < close_index \
                    and tokens[val_k + 1].kind == "NUMBER":
                end_i = val_k + 1
                value = -_number_value(tokens[val_k + 1].value)
                value_type = "number"
            else:
                try:
                    value, value_type = _literal_python(value_tok_start)
                except _ParseError:
                    value, value_type = None, "raw"
                    end_i = _scan_expression_end(tokens, val_k, close_index)
            if value_type != "raw":
                nxt_pos = end_i + 1
                if nxt_pos < close_index and tokens[nxt_pos].kind not in (
                        ",", ";", "NEWLINE", "COMMENT"):
                    end_i = _scan_expression_end(tokens, val_k, close_index)
                    value, value_type = None, "raw"
            after = end_i + 1
        raw_value = text[value_tok_start.start:tokens[end_i].end]
        last_tok = tokens[end_i]
        inline_comment: str | None = None
        p = after
        while p < close_index:
            token = tokens[p]
            if token.kind in (",", ";"):
                last_tok = token
                p += 1
                continue
            if token.kind == "COMMENT":
                if inline_comment is None and token.line == last_tok.line:
                    inline_comment = token.value.strip()
                last_tok = token
                p += 1
                continue
            if token.kind == "NEWLINE":
                p += 1
                break
            break
        if p == k:
            p += 1
        fields.append(_Field(
            key=key,
            key_kind=key_kind,
            raw_key=raw_key,
            value=value,
            value_type=value_type,
            raw_value=raw_value,
            key_start=start_tok.start,
            value_start=value_tok_start.start,
            value_end=tokens[end_i].end,
            start_line=start_tok.line,
            end_line=last_tok.line + 1,
            comment=inline_comment,
            value_tokens=value_tokens,
        ))
        k = p
    return fields


def _advance_to_line_end(tokens: list[_Token], start: int, limit: int) -> int:
    index = start
    while index < limit and tokens[index].kind != "NEWLINE":
        index += 1
    return index + 1 if index < limit else limit


def _parse_sections(lines: list[str]) -> list[Section]:
    sections: list[Section] = []
    index = 0
    while index + 2 < len(lines):
        first = _line_body(lines[index]).strip()
        middle = _line_body(lines[index + 1]).strip()
        third = _line_body(lines[index + 2]).strip()
        if (_SECTION_BAR_RE.match(first) and _SECTION_BAR_RE.match(third)
                and middle.startswith("--")
                and not _SECTION_BAR_RE.match(middle)):
            match = _SECTION_NAME_RE.match(middle)
            name = match.group(1).strip() if match else middle[2:].strip()
            sections.append(Section(name, index, index + 3, len(lines)))
            index += 3
        else:
            index += 1
    for position, section in enumerate(sections):
        if position + 1 < len(sections):
            section.end_line = sections[position + 1].header_line
    return sections


def _parse_stamps(lines: list[str]) -> tuple[dict[str, Stamp], dict[str, int]]:
    stamps: dict[str, Stamp] = {}
    lines_by_name: dict[str, int] = {}
    for index, line in enumerate(lines):
        body = _line_body(line).strip()
        match = _STAMP_RE.match(body)
        if not match:
            continue
        label = match.group(1)
        value = match.group(2).strip()
        name = {"release": "release", "mission version": "mission_version",
                "map": "map"}[label]
        stamps[name] = Stamp(name, label, value, index)
        lines_by_name[name] = index
    return stamps, lines_by_name


def _clean_row_label(comment: str | None) -> str | None:
    if not comment:
        return None
    label = re.sub(r"^\s*eras\s*=\s*[^;]*;\s*", "", comment, flags=re.IGNORECASE).strip()
    return label or comment.strip()


def _extract_cells(
    tokens: list[_Token],
    token_range: tuple[int, int] | None,
    field_map: Mapping[str, FieldSpec],
    text: str,
    tuple_names: tuple[str, ...] = (),
) -> dict[str, FieldCell]:
    if token_range is None:
        return {}
    open_index, close_index = token_range
    if open_index >= len(tokens) or close_index >= len(tokens):
        return {}
    if tokens[open_index].kind != "{" or tokens[close_index].kind != "}":
        return {}
    cells: dict[str, FieldCell] = {}
    members = _parse_table_fields(tokens, open_index, close_index, text)
    if tuple_names and len(members) != len(tuple_names):
        return {}
    for index, field_obj in enumerate(members):
        if tuple_names:
            if field_obj.key_kind != "array" or field_obj.value_type not in ("boolean", "number", "string"):
                return {}
            name = str(index + 1)
        elif field_obj.key_kind == "identifier" and isinstance(field_obj.key, str):
            name = field_obj.key
        else:
            continue
        spec = field_map.get(name)
        cells[name] = FieldCell(
            name=name,
            label=tuple_names[index] if tuple_names else (spec.label if spec else name),
            type=spec.type if spec else field_obj.value_type,
            value=field_obj.value,
            value_raw=field_obj.raw_value,
            value_start=field_obj.value_start,
            value_end=field_obj.value_end,
        )
    return cells


class ConfigDocument:
    """Parsed representation of a Foothold ``Config.lua`` document."""

    def __init__(
        self,
        text: str,
        eol: str,
        lines: list[str],
        line_offsets: list[int],
        tokens: list[_Token],
        stamps: dict[str, Stamp],
        stamp_lines: dict[str, int],
        sections: list[Section],
        settings: list[Setting],
    ):
        self.text = text
        self.eol = eol
        self.lines = lines
        self.line_offsets = line_offsets
        self.tokens = tokens
        self.stamps = stamps
        self.stamp_lines = stamp_lines
        self.sections = sections
        self.settings = settings
        self.settings_by_key = {setting.key: setting for setting in settings}

    @classmethod
    def parse(cls, text: str) -> "ConfigDocument":
        eol = EOL_CRLF if "\r\n" in text else EOL_LF
        lines = _split_lines(text)
        line_offsets = [0]
        for line in lines:
            line_offsets.append(line_offsets[-1] + len(line))
        tokens = _tokenize(text)
        stamps, stamp_lines = _parse_stamps(lines)
        sections = _parse_sections(lines)

        settings: list[Setting] = []
        block_depth = 0
        brace_depth = 0
        statement_start = True
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.kind == "NEWLINE":
                statement_start = True
                index += 1
                continue
            if token.kind == "COMMENT":
                index += 1
                continue
            if (statement_start and block_depth == 0 and brace_depth == 0
                    and token.kind == "NAME"):
                name_end, dotted_key = _scan_dotted_name(tokens, index)
                nxt = name_end + 1
                while nxt < len(tokens) and tokens[nxt].kind == "COMMENT":
                    nxt += 1
                if (nxt < len(tokens) and tokens[nxt].kind == "="
                        and not (nxt + 1 < len(tokens) and tokens[nxt + 1].kind == "=")):
                    setting, next_index = _parse_assignment(
                        index, nxt, tokens, text, lines, key=dotted_key)
                    if setting is not None:
                        settings.append(setting)
                    index = next_index
                    statement_start = False
                    continue
            if token.kind == "NAME":
                if token.value in ("if", "function", "do", "repeat"):
                    block_depth += 1
                elif token.value in ("end", "until"):
                    block_depth = max(0, block_depth - 1)
            elif token.kind == "{":
                brace_depth += 1
            elif token.kind == "}":
                brace_depth = max(0, brace_depth - 1)
            statement_start = token.kind == ";"
            index += 1

        for setting in settings:
            setting.section = _section_for(sections, setting.line)
            if setting.table is not None:
                setting.string_list = _build_string_list(
                    lines, line_offsets, setting)
        for section in sections:
            section.keys = [s.key for s in settings
                            if section.header_line < s.line < section.end_line]

        return cls(text, eol, lines, line_offsets, tokens, stamps, stamp_lines,
                   sections, settings)

    # -- lookups -----------------------------------------------------------

    def setting(self, key: str) -> Setting:
        return self.settings_by_key[key]

    def __getitem__(self, key: str) -> Setting:
        return self.settings_by_key[key]

    def __contains__(self, key: str) -> bool:
        return key in self.settings_by_key

    # -- edit API ----------------------------------------------------------

    def _finish(self, new_text: str, validate: bool) -> str:
        if validate:
            result = check_syntax(new_text)
            if not result.ok:
                raise LuaSyntaxError(result.error or "Lua syntax error")
        return new_text

    def _replace_span(self, start: int, end: int, replacement: str) -> str:
        return self.text[:start] + replacement + self.text[end:]

    def set_scalar(self, key: str, value: Any, *, validate: bool = True) -> str:
        setting = self.setting(key)
        if setting.value_type not in ("boolean", "number", "string", "nil"):
            raise UnsupportedEditError(
                f"{key!r} is a {setting.value_type} setting; use a table edit")
        rendered = _render_value(value)
        new_text = self._replace_span(setting.value_start, setting.value_end, rendered)
        return self._finish(new_text, validate)

    def pick_valid_value(self, key: str, literal: str, *, validate: bool = True) -> str:
        setting = self.setting(key)
        choices = setting.effective_choices
        literals = [choice.literal for choice in choices]
        if literal not in literals:
            raise ValueError(f"{literal!r} is not one of {literals!r} for {key}")
        python_value = _value_from_valid_literal(literal, setting.value_type)
        rendered = _render_value(python_value)
        new_text = self._replace_span(setting.value_start, setting.value_end, rendered)
        return self._finish(new_text, validate)

    def toggle_table_row(self, key: str, row_key: Any, *, validate: bool = True) -> str:
        setting = self.setting(key)
        if not setting.table:
            raise UnsupportedEditError(f"{key!r} is not a table setting")
        row = setting.table.row(row_key)
        if row.value_type != "boolean":
            raise UnsupportedEditError(f"row {row_key!r} of {key!r} is not a boolean")
        rendered = "true" if not row.value else "false"
        new_text = self._replace_span(row.value_start, row.value_end, rendered)
        return self._finish(new_text, validate)

    def edit_field_table_cell(
        self, key: str, row_key: Any, field_name: str, value: Any, *, validate: bool = True
    ) -> str:
        setting = self.setting(key)
        if not setting.table:
            raise UnsupportedEditError(f"{key!r} is not a table setting")
        row = setting.table.row(row_key)
        spec = setting.gui.field_map.get(field_name)
        cell = row.cells.get(field_name)
        declared_type = spec.type if spec else (cell.type if cell else None)
        rendered = _render_typed_value(value, declared_type)
        if cell is not None:
            new_text = self._replace_span(cell.value_start, cell.value_end, rendered)
            return self._finish(new_text, validate)
        if isinstance(row.value, list):
            raise UnsupportedEditError(f"unknown positional field {field_name!r} in {key!r}")
        if row.value_type != "table" or not row.value_raw.startswith("{"):
            raise UnsupportedEditError(
                f"row {row_key!r} of {key!r} is not a table and has no {field_name!r} cell")
        close_at = row.value_end - 1
        if close_at < row.value_start or self.text[close_at] != "}":
            raise UnsupportedEditError(
                f"row {row_key!r} of {key!r} has no inline table to add {field_name!r} to")
        separator = ", " if row.cells else " "
        addition = f"{separator}{field_name} = {rendered} "
        new_text = self._replace_span(close_at, close_at, addition)
        return self._finish(new_text, validate)

    def render_row_value(self, row: Row, value: Any) -> str:
        level = _long_bracket_level(row.value_raw, 0)
        if level is None or not isinstance(value, str) or "\r" in value:
            return _render_typed_value(value, row.value_type)
        # Preserve multiline editing and keep any closing delimiter inside the message literal.
        if value.startswith("\n") or row.value_raw[level + 2:].startswith(("\r", "\n")):
            value = "\n" + value
        marker = "=" * level
        while "]" + marker + "]" in value + "]" + marker:
            marker += "="
        return "[" + marker + "[" + value.replace("\n", self.eol) + "]" + marker + "]"

    def _table_row_value_edit(self, key: str, row_key: Any, value: Any) -> tuple[int, int, str]:
        setting = self.setting(key)
        if not setting.table:
            raise UnsupportedEditError(f"{key!r} is not a table setting")
        row = setting.table.row(row_key)
        if row.value_type not in ("number", "string", "boolean"):
            raise UnsupportedEditError(
                f"row {row_key!r} of {key!r} is {row.value_type}; only a scalar value row can be set")
        return row.value_start, row.value_end, self.render_row_value(row, value)

    def set_table_row_value(
        self, key: str, row_key: Any, value: Any, *, validate: bool = True
    ) -> str:
        return self._finish(self._replace_span(*self._table_row_value_edit(key, row_key, value)), validate)

    def set_table_row_values(self, changes: Mapping[tuple[str, Any], Any], *, validate: bool = True) -> str:
        edits = (self._table_row_value_edit(key, row_key, value)
                 for (key, row_key), value in changes.items())
        return self._finish(self._replace_spans(edits), validate)

    def default_values(self, source: ConfigDocument, *, eligible=None) -> list[DefaultValue]:
        """Comparable primitive settings and rows. Keep the target's layout and metadata."""
        choices = []
        scalar_types = ("boolean", "number", "string")
        for setting in self.settings:
            default = source.settings_by_key.get(setting.key)
            if (not setting.section or self.settings_by_key[setting.key] is not setting
                    or default is None or setting.value_type != default.value_type):
                continue
            if setting.key in INTERNAL_SETTINGS or setting.gui.testing or default.gui.testing:
                continue
            label = guimetadata.setting_label(setting.key, setting.label)
            if (setting.value_type in scalar_types and setting.value != default.value
                    and (eligible is None or eligible(setting, None, default.value))):
                choices.append(DefaultValue(setting.section, label, setting.raw_value,
                                            _render_value(default.value), setting.value_start, setting.value_end))
            if setting.table is None or default.table is None or setting.string_list is not None:
                continue
            defaults = {row.key: row for row in default.table.rows}
            rows = {row.key: row for row in setting.table.rows}
            for row in rows.values():
                incoming = defaults.get(row.key)
                if (incoming is None or row.key_kind == "array" or row.value_type != incoming.value_type
                        or row.value == incoming.value):
                    continue
                item = f"{label} · {row.label or row.key}"
                if row.value_type in scalar_types and (eligible is None or eligible(setting, row, incoming.value)):
                    choices.append(DefaultValue(setting.section, item, row.value_raw, self.render_row_value(row, incoming.value),
                                                row.value_start, row.value_end))
                if eligible is not None:
                    for name, cell in row.cells.items():
                        other = incoming.cells.get(name)
                        if (other is not None and cell.accepts(other)
                                and cell.value != other.value and eligible(setting, row, other.value)):
                            choices.append(DefaultValue(setting.section, f"{item} · {cell.label or name}",
                                                        cell.value_raw, _render_value(other.value),
                                                        cell.value_start, cell.value_end))
        return choices

    def restore_default_values(self, choices: Iterable[DefaultValue], *, validate: bool = True) -> str:
        edits = {(choice.start, choice.end, choice.default) for choice in choices}
        return self._finish(self._replace_spans(edits), validate)

    def nested_numbers(self, key: str) -> list[NestedNumber]:
        """Numeric literals exactly three keys below the named Config table."""
        setting = self.setting(key)
        if setting.table is None:
            return []
        start = bisect_left(self.tokens, setting.value_start, key=lambda token: token.start)
        end = bisect_left(self.tokens, setting.value_end, key=lambda token: token.start) - 1
        numbers = []

        def collect(bounds: tuple[int, int], prefix: tuple) -> None:
            for index, field in enumerate(_parse_table_fields(self.tokens, *bounds, self.text), start=1):
                path = (*prefix, field.key if field.key is not None else index)
                if len(path) == 3 and field.value_type == "number":
                    numbers.append(NestedNumber(path, field.value, field.value_start, field.value_end))
                elif len(path) < 3 and field.value_tokens is not None:
                    collect(field.value_tokens, path)

        collect((start, end), ())
        return numbers

    def set_nested_numbers(self, changes: Iterable[tuple[NestedNumber, int | float]]) -> str:
        edits = ((cell.start, cell.end, _render_value(value)) for cell, value in changes)
        return self._finish(self._replace_spans(edits), True)

    def callsign_rows(self):
        """Keep source positions separate from the alphabetic order in the editor."""
        rows = []
        seen = set()
        for group in self.setting("CallsignOverrides").rows:
            if group.key_kind not in ("identifier", "bracket_string") or group.key in seen:
                return None
            seen.add(group.key)
            start = bisect_left(self.tokens, group.value_start, key=lambda token: token.start)
            end = bisect_left(self.tokens, group.value_end, key=lambda token: token.start) - 1
            if self.tokens[start].kind != "{" or self.tokens[end].kind != "}":
                return None
            for row in _parse_table_fields(self.tokens, start, end, self.text):
                if row.key_kind not in ("identifier", "bracket_string") or not row.value_tokens:
                    return None
                cells = _parse_table_fields(self.tokens, *row.value_tokens, self.text)
                if len(cells) != 4 or any(c.key is not None or c.value_type != "number" for c in cells):
                    return None
                rows.append((group.key, row, cells))
        return rows

    def edit_callsigns(self, rows, changes, removed, additions) -> str:
        """Rename keys and patch IFF literals in one pass without rewriting the surrounding Lua."""
        edits = []
        names = set()
        last = {}

        def check(aircraft, name, codes):
            if not name or re.search(r"[\x00-\x1f\x7f-\x9f]", name):
                raise ValueError("Enter a callsign without control characters.")
            if (aircraft, name) in names:
                raise ValueError(f"{aircraft} already has a callsign named {name}.")
            names.add((aircraft, name))
            if len(codes) != 4 or any(not re.fullmatch(r"[0-7]{1,4}", code) for code in codes):
                raise ValueError("Each IFF code must be one to four digits from 0 to 7.")

        for index, (aircraft, row, cells) in enumerate(rows, 1):
            if index in removed:
                left, right = self.line_offsets[row.start_line], self.line_offsets[row.end_line]
                if self.text[left:row.key_start].strip() or not _tail_is_row_only(self.text[row.value_end:right]):
                    raise UnsupportedEditError("A removed callsign must occupy its own line.")
                edits.append((left, right, ""))
                continue
            last[aircraft] = row
            name, codes = changes[index]
            check(aircraft, name, codes)
            if name != row.key:
                edits.append((row.key_start, row.key_start + len(row.raw_key), f"[{_lua_quote(name)}]"))
            for code, cell in zip(codes, cells):
                if code != cell.raw_value:
                    edits.append((cell.value_start, cell.value_end, code))
        for aircraft, new_rows in additions.items():
            group = self.setting("CallsignOverrides").table.row(aircraft)
            insert = self.line_offsets[group.end_line - 1]
            indent = self.text[insert:group.value_end - 1]
            if indent.strip():
                raise UnsupportedEditError("Expected a separate closing line for the aircraft.")
            previous = last.get(aircraft)
            if previous and not self.text[previous.value_end:].lstrip().startswith((",", ";")):
                edits.append((previous.value_end, previous.value_end, ","))
            lines = []
            for name, codes in new_rows:
                check(aircraft, name, codes)
                lines.append(indent + "    [" + _lua_quote(name) + "] = {" + ", ".join(codes) + "}," + self.eol)
            edits.append((insert, insert, "".join(lines)))
        return self._finish(self._replace_spans(edits), True) if edits else self.text

    def edit_stage_rows(self, key: str, changes, removals, additions) -> str:
        """Apply numeric and structural edits against the same original row positions."""
        edits = [(cell.start, cell.end, _render_value(value)) for cell, value in changes]
        for name in removals.keys() | additions.keys():
            group = self.setting(key).table.row(name)
            start = bisect_left(self.tokens, group.value_start, key=lambda token: token.start)
            end = bisect_left(self.tokens, group.value_end, key=lambda token: token.start) - 1
            rows = _parse_table_fields(self.tokens, start, end, self.text)
            removed = removals.get(name, set())
            if not removed.issubset(range(1, len(rows) + 1)) or any(row.key is not None for row in rows):
                raise UnsupportedEditError("Expected numbered stage rows in source order.")
            for index in removed:
                row = rows[index - 1]
                left, right = self.line_offsets[row.start_line], self.line_offsets[row.end_line]
                if self.text[left:row.value_start].strip() or not _tail_is_row_only(self.text[row.value_end:right]):
                    raise UnsupportedEditError("A removed stage row must occupy its own line.")
                edits.append((left, right, ""))
            if name in additions:
                insert = self.line_offsets[group.end_line - 1]
                indent = self.text[insert:group.value_end - 1]
                if indent.strip():
                    raise UnsupportedEditError("Expected a separate closing line for the stage list.")
                prefix = self.text[self.line_offsets[rows[0].start_line]:rows[0].value_start] if rows else indent + "\t"
                if prefix.strip():
                    raise UnsupportedEditError("Expected a separate line for each stage row.")
                previous = next((row for i, row in reversed(list(enumerate(rows, 1))) if i not in removed), None)
                if previous and not self.text[previous.value_end:].lstrip().startswith((",", ";")):
                    edits.append((previous.value_end, previous.value_end, ","))
                lines = [prefix + "{ player = " + _render_value(player) + ", amount = " + _render_value(amount)
                         + " }," + self.eol for player, amount in additions[name]]
                edits.append((insert, insert, "".join(lines)))
        return self._finish(self._replace_spans(edits), True)

    def set_escort_rows(self, changes: Mapping[str, list]) -> str:
        """Only replace tuples whose enabled flag or CAP selection changed."""
        rows = self.setting("EscortTypeByPlayerType").rows
        edits = [(row.value_start, row.value_end, _render_value(changes[row.key]))
                 for row in rows if row.key in changes]
        return self._finish(self._replace_spans(edits), True)

    def warehouse_catalog(self) -> dict[str, list[str]]:
        """Apply the Manager's two carrier corrections without rewriting older catalogs."""
        catalog = dict(self.setting("WarehouseWeaponLocationAirbases").value)
        if "South Atlantic" in catalog:
            catalog["South Atlantic"] = list(dict.fromkeys([*catalog["South Atlantic"], "CVN-72", "CVN-74", "Tarawa"]))
        if "Persian Gulf" in catalog:
            catalog["Persian Gulf"] = [name for name in catalog["Persian Gulf"] if name != "CVN-73"]
        return catalog

    def edit_weapon_locations(self, changes: Mapping[str, Mapping[str, list[str]]]) -> str:
        """Patch individual weapon rules, retaining comments and the other missions verbatim."""
        rules = self.setting("WarehouseWeaponsAllowedAtAirbases")
        catalog = self.warehouse_catalog()
        missions = {row.key: row for row in rules.rows}
        edits = []
        for mission, weapons in changes.items():
            if mission not in catalog:
                raise ValueError("Choose a mission in the warehouse catalog.")
            group = missions.get(mission)
            existing = {}
            if group:
                if group.value_type != "table":
                    raise UnsupportedEditError("Expected a table of warehouse rules.")
                start = bisect_left(self.tokens, group.value_start, key=lambda token: token.start)
                end = bisect_left(self.tokens, group.value_end, key=lambda token: token.start) - 1
                fields = _parse_table_fields(self.tokens, start, end, self.text)
                existing = {field.key: field for field in fields}
                if len(existing) != len(fields):
                    raise UnsupportedEditError("Duplicate weapon rules in " + mission)
            added = []
            for weapon, names in weapons.items():
                current = existing.get(weapon)
                if not current and (not weapon.strip() or not weapon.isprintable()):
                    raise ValueError("Enter an exact DCS weapon ID.")
                if not set(names).issubset(catalog[mission]):
                    raise ValueError("Choose warehouses from the selected mission.")
                if current and not names:
                    edits.append((current.key_start, current.value_end, ""))
                    pos = bisect_left(self.tokens, current.value_end, key=lambda token: token.start)
                    if self.tokens[pos].kind in (",", ";"):
                        edits.append((self.tokens[pos].start, self.tokens[pos].end, ""))
                elif current and set(current.value) != set(names):
                    edits.append((current.value_start, current.value_end, _render_value(sorted(set(names)))))
                elif not current and names:
                    added.append(f"        [{_lua_quote(weapon)}] = {_render_value(sorted(set(names)))},")
            if added:
                block = self.eol + self.eol.join(added)
                if not group:
                    block = self.eol + f"    [{_lua_quote(mission)}] = {{" + block + self.eol + "    },"
                insert = (group or rules).value_start + 1
                edits.append((insert, insert, block))
        return self._finish(self._replace_spans(edits), True)

    def _replace_spans(self, edits: Iterable[tuple[int, int, str]]) -> str:
        parts = []
        cursor = 0
        for start, end, rendered in sorted(edits):
            parts.extend((self.text[cursor:start], rendered))
            cursor = end
        parts.append(self.text[cursor:])
        return "".join(parts)

    def set_string_list_item_active(
        self, key: str, value: str, active: bool, *, validate: bool = True
    ) -> str:
        setting = self.setting(key)
        string_list = setting.string_list
        if string_list is None:
            raise UnsupportedEditError(f"{key!r} is not a string-list table")
        current = string_list.find(value, active=not active)
        if current is None:
            if string_list.find(value, active=active) is not None:
                return self.text
            raise UnsupportedEditError(f"{value!r} is not in the string list {key!r}")
        new_text = _rewrite_string_list_line(
            self.text, self.lines, self.line_offsets, current.line, bool(active))
        return self._finish(new_text, validate)

    def add_string_list_item(
        self,
        key: str,
        value: str,
        active: bool = True,
        comment: str | None = None,
        *,
        validate: bool = True,
    ) -> str:
        setting = self.setting(key)
        string_list = setting.string_list
        table = setting.table
        if string_list is None or table is None:
            raise UnsupportedEditError(f"{key!r} is not a string-list table")
        if string_list.find(value, active=True) is not None \
                or string_list.find(value, active=False) is not None:
            raise UnsupportedEditError(f"{value!r} is already in the string list {key!r}")
        close_body = _line_body(self.lines[table.close_line])
        brace_at = close_body.find("}")
        if brace_at == -1 or close_body[:brace_at].strip():
            raise UnsupportedEditError(
                f"{key!r} must close on its own line to add a string item byte-safely")
        existing = string_list.active + string_list.commented
        if existing:
            indent = existing[0].indent
        else:
            indent = close_body[:brace_at] + "    "
        literal = _lua_quote(str(value))
        comment_part = f" -- {comment}" if comment else ""
        prefix = "" if active else "-- "
        new_line = f"{indent}{prefix}{literal},{comment_part}{self.eol}"
        insertion = self.line_offsets[table.close_line]
        base_text = self.text
        if string_list.active:
            last = string_list.active[-1]
            if not _item_ends_with_separator(base_text, last):
                base_text = base_text[:last.value_end] + "," + base_text[last.value_end:]
                insertion += 1
        new_text = base_text[:insertion] + new_line + base_text[insertion:]
        return self._finish(new_text, validate)

    def remove_string_list_item(
        self, key: str, value: str, *, validate: bool = True
    ) -> str:
        setting = self.setting(key)
        string_list = setting.string_list
        if string_list is None:
            raise UnsupportedEditError(f"{key!r} is not a string-list table")
        item = string_list.find(value, active=True) or string_list.find(value, active=False)
        if item is None:
            raise UnsupportedEditError(f"{value!r} is not in the string list {key!r}")
        start = self.line_offsets[item.line]
        end = self.line_offsets[item.line + 1] if item.line + 1 < len(self.line_offsets) \
            else len(self.text)
        new_text = self.text[:start] + self.text[end:]
        return self._finish(new_text, validate)

    def add_row(
        self,
        key: str,
        row_key: Any = None,
        value: Any = None,
        *,
        comment: str | None = None,
        gui: Mapping[str, str] | None = None,
        validate: bool = True,
    ) -> str:
        setting = self.setting(key)
        table = setting.table
        if not table:
            raise UnsupportedEditError(f"{key!r} is not a table setting")
        close_line_body = _line_body(self.lines[table.close_line])
        brace_at = close_line_body.find("}")
        if brace_at == -1 or close_line_body[:brace_at].strip():
            raise UnsupportedEditError(
                f"{key!r} must close on its own line to add a row byte-safely")
        if table.rows:
            first = table.rows[0]
            indent = re.match(r"\s*", _line_body(self.lines[first.line])).group(0)
        else:
            indent = close_line_body[:brace_at] + "    "
        editor = setting.gui.editor or ""
        fields = setting.gui.fields
        is_array = table.kind == "array"
        if is_array:
            rendered_value = _render_array_item(value, fields)
            body = rendered_value
        else:
            if row_key is None:
                raise ValueError(f"{key!r} needs a row key")
            if any(row.key == row_key for row in table.rows):
                raise UnsupportedEditError(
                    f"{key!r} already has a row keyed {row_key!r}")
            key_kind = table.rows[0].key_kind if table.rows else (
                "bracket_number" if isinstance(row_key, int) else "bracket_string")
            if key_kind == "identifier" and isinstance(row_key, str) and row_key.isidentifier():
                key_text = row_key
            elif isinstance(row_key, int):
                key_text = f"[{row_key}]"
            else:
                key_text = f"[{_lua_quote(str(row_key))}]"
            if editor in ("fieldTable", "linkedTable") or fields:
                rendered_value = _render_field_table_row(value, fields)
            else:
                rendered_value = _render_value(value)
            body = f"{key_text} = {rendered_value}"
        comment_part = f" -- {comment}" if comment else ""
        new_line = f"{indent}{body},{comment_part}{self.eol}"
        gui_lines = ""
        if gui:
            attributes = " ".join(
                f'{name}="{_lua_gui_escape(str(val))}"' for name, val in gui.items())
            if attributes:
                gui_lines = f"{indent}-- @gui {attributes}{self.eol}"
        insertion = self.line_offsets[table.close_line]
        base_text = self.text
        if table.rows and not _row_ends_with_separator(self.text, table.rows[-1]):
            last = table.rows[-1]
            insert_at = last.value_end
            if insert_at > last.value_start and self.text[insert_at - 1:insert_at] in (",", ";"):
                pass
            else:
                base_text = base_text[:insert_at] + "," + base_text[insert_at:]
                insertion += 1
        new_text = base_text[:insertion] + gui_lines + new_line + base_text[insertion:]
        return self._finish(new_text, validate)

    def remove_row(self, key: str, row_key: Any, *, validate: bool = True) -> str:
        setting = self.setting(key)
        if not setting.table:
            raise UnsupportedEditError(f"{key!r} is not a table setting")
        row = setting.table.row(row_key)
        line_start = self.line_offsets[row.line]
        if self.text[line_start:row.key_start].strip():
            raise UnsupportedEditError(
                f"row {row_key!r} of {key!r} does not start on its own line")
        end_line_start = self.line_offsets[row.end_line - 1]
        end_line_body = _line_body(self.lines[row.end_line - 1])
        tail = end_line_body[row.value_end - end_line_start:]
        if not _tail_is_row_only(tail):
            raise UnsupportedEditError(
                f"row {row_key!r} of {key!r} shares its line with another token")
        start_line = row.comment_start_line if row.comment_start_line is not None else row.line
        start = self.line_offsets[start_line]
        end = self.line_offsets[row.end_line] if row.end_line < len(self.line_offsets) else len(self.text)
        new_text = self.text[:start] + self.text[end:]
        return self._finish(new_text, validate)


def _tail_is_row_only(tail: str) -> bool:
    rest = tail.strip()
    while rest[:1] in (",", ";"):
        rest = rest[1:].lstrip()
    if not rest:
        return True
    return rest.startswith("--") and "\n" not in rest and "\r" not in rest


def _row_ends_with_separator(text: str, row: Row) -> bool:
    position = row.value_end
    line_end = text.find("\n", position)
    if line_end == -1:
        line_end = len(text)
    tail = text[position:line_end]
    if "--" in tail:
        tail = tail.split("--", 1)[0]
    return "," in tail or ";" in tail


def _item_ends_with_separator(text: str, item: StringListItem) -> bool:
    line_end = text.find("\n", item.value_end)
    if line_end == -1:
        line_end = len(text)
    tail = text[item.value_end:line_end]
    if "--" in tail:
        tail = tail.split("--", 1)[0]
    return "," in tail or ";" in tail


def _rewrite_string_list_line(
    text: str,
    lines: list[str],
    line_offsets: list[int],
    line: int,
    active: bool,
) -> str:
    """Comment out or uncomment one string-list item line, keeping indent, comment and EOL."""
    line_text = lines[line]
    body = _line_body(line_text)
    eol = line_text[len(body):]
    stripped = body.lstrip(" \t")
    indent = body[:len(body) - len(stripped)]
    if active:
        if stripped.startswith("--"):
            rest = stripped[2:]
            if rest.startswith(" "):
                rest = rest[1:]
            new_body = indent + rest
        else:
            new_body = body
    else:
        new_body = body if stripped.startswith("--") else indent + "-- " + stripped
    start = line_offsets[line]
    return text[:start] + new_body + eol + text[start + len(line_text):]


def _section_for(sections: list[Section], line: int) -> str | None:
    name: str | None = None
    for section in sections:
        if section.header_line < line:
            name = section.name
        else:
            break
    return name


def _scan_dotted_name(tokens: list[_Token], index: int) -> tuple[int, str]:
    """Return the last token index of a ``NAME ( "." NAME )*`` chain and its dotted key."""
    parts = [tokens[index].value]
    k = index + 1
    while k + 1 < len(tokens) and tokens[k].kind == "." and tokens[k + 1].kind == "NAME":
        parts.append(tokens[k + 1].value)
        k += 2
    return k - 1, ".".join(parts)


def _parse_assignment(
    name_index: int,
    eq_index: int,
    tokens: list[_Token],
    text: str,
    lines: list[str],
    key: str | None = None,
) -> tuple[Setting | None, int]:
    name_token = tokens[name_index]
    key = key or name_token.value
    rhs_index = _next_sig(tokens, eq_index + 1, len(tokens))
    if rhs_index >= len(tokens):
        return None, eq_index + 1
    first = tokens[rhs_index]
    if first.kind == "{":
        match = _match_brace(tokens, rhs_index, len(tokens))
        if match is None:
            return None, rhs_index
        end_index = match
        value, value_type = _parse_literal_tokens(tokens, rhs_index, match, text)
        raw_value = text[first.start:tokens[match].end]
        value_start = first.start
        value_end = tokens[match].end
        token_range = (rhs_index, match)
    else:
        end_index = rhs_index
        if first.kind == "-" and rhs_index + 1 < len(tokens) \
                and tokens[rhs_index + 1].kind == "NUMBER":
            end_index = rhs_index + 1
            value = -_number_value(tokens[rhs_index + 1].value)
            value_type = "number"
        else:
            try:
                value, value_type = _literal_python(first)
            except _ParseError:
                value, value_type = None, "raw"
                end_index = _scan_expression_end(tokens, rhs_index, len(tokens))
        if value_type != "raw":
            nxt = end_index + 1
            if nxt < len(tokens) and tokens[nxt].kind not in (
                    "NEWLINE", "COMMENT", ";", "}"):
                end_index = _scan_expression_end(tokens, rhs_index, len(tokens))
                value, value_type = None, "raw"
        raw_value = text[first.start:tokens[end_index].end]
        value_start = first.start
        value_end = tokens[end_index].end
        token_range = None

    end_line = tokens[end_index].line + 1
    inline_comment: str | None = None
    trailing = end_index + 1
    if (trailing < len(tokens) and tokens[trailing].kind == "COMMENT"
            and tokens[trailing].line == tokens[end_index].line):
        inline_comment = tokens[trailing].value.strip()

    comments, comment_start = _attached_comments(lines, name_token.line)
    gui = _merge_gui_attributes(comments)

    table: Table | None = None
    if value_type == "table" and token_range is not None:
        table = _build_table(tokens, token_range, text, lines, gui, comments)

    setting = Setting(
        key=key,
        line=name_token.line,
        end_line=end_line,
        section=None,
        value_type=value_type,
        value=value,
        raw_value=raw_value,
        value_start=value_start,
        value_end=value_end,
        inline_comment=inline_comment,
        comments=comments,
        comment_start_line=comment_start,
        gui=gui,
        table=table,
    )
    return setting, end_index + 1


def _build_table(
    tokens: list[_Token],
    token_range: tuple[int, int],
    text: str,
    lines: list[str],
    gui: GuiAttributes,
    comments: list[str],
) -> Table:
    open_index, close_index = token_range
    raw_fields = _parse_table_fields(tokens, open_index, close_index, text)
    field_map = gui.field_map
    use_comment = (gui.row_label or "").casefold() == "comment"
    tuple_names = guimetadata.tuple_field_names(comments) if not field_map else ()
    rows: list[Row] = []
    for position, raw in enumerate(raw_fields, start=1):
        if raw.key is None:
            key: Any = position
            key_kind = "array"
        else:
            key = raw.key
            key_kind = raw.key_kind
        comments, comment_start = _attached_comments(lines, raw.start_line)
        row_gui = _merge_gui_attributes(comments)
        label: str | None = None
        if use_comment:
            label = _clean_row_label(raw.comment)
        cells = {}
        if field_map or (tuple_names and isinstance(raw.value, list)):
            cells = _extract_cells(tokens, raw.value_tokens, field_map, text, tuple_names)
        rows.append(Row(
            index=position,
            key=key,
            key_kind=key_kind,
            raw_key=raw.raw_key,
            line=raw.start_line,
            end_line=raw.end_line,
            value=raw.value,
            value_type=raw.value_type,
            value_raw=raw.raw_value,
            key_start=raw.key_start,
            value_start=raw.value_start,
            value_end=raw.value_end,
            comment=raw.comment,
            label=label,
            comments=comments,
            comment_start_line=comment_start,
            gui=row_gui,
            cells=cells,
        ))
    if not rows:
        kind = "empty"
    elif all(row.key_kind == "array" for row in rows):
        kind = "array"
    elif all(isinstance(row.key, (int, float))
             and not isinstance(row.key, bool) for row in rows):
        kind = "tuple"
    else:
        kind = "keyed"
    return Table(kind, rows, tokens[open_index].line, tokens[close_index].line)


def _build_string_list(
    lines: list[str],
    line_offsets: list[int],
    setting: Setting,
) -> StringListTable | None:
    """Active array items plus the ``-- "x",`` commented lines inside the same table."""
    table = setting.table
    if table is None or table.kind not in ("array", "empty"):
        return None
    if any(row.value_type != "string" for row in table.rows):
        return None
    active: list[StringListItem] = []
    row_lines: set[int] = set()
    for row in table.rows:
        body = _line_body(lines[row.line]) if row.line < len(lines) else ""
        indent = body[:len(body) - len(body.lstrip(" \t"))]
        active.append(StringListItem(
            value=row.value,
            line=row.line,
            indent=indent,
            value_start=row.value_start,
            value_end=row.value_end,
            active=True,
            comment=row.comment,
        ))
        row_lines.update(range(row.line, row.end_line))
    commented: list[StringListItem] = []
    for line_index in range(table.open_line + 1, table.close_line):
        if line_index in row_lines or line_index >= len(lines):
            continue
        body = _line_body(lines[line_index])
        match = _COMMENTED_ITEM_RE.match(body)
        if not match:
            continue
        line_start = line_offsets[line_index]
        comment_raw = match.group("comment")
        commented.append(StringListItem(
            value=_decode_short_string(match.group("literal")),
            line=line_index,
            indent=match.group("indent"),
            value_start=line_start + match.start("literal"),
            value_end=line_start + match.end("literal"),
            active=False,
            comment=comment_raw[2:].strip() if comment_raw else None,
        ))
    return StringListTable(active, commented)


# -- Lua rendering ---------------------------------------------------------

_QUOTED_CHOICE_RE = re.compile(r'"([^"]+)"|\'([^\']+)\'')
_PROSE_CHOICE_HINTS = ("valid", "one of", "set ")


def _choice_description(setting: Setting) -> str:
    """The setting's own prose: comment block without ``@gui`` lines plus the inline comment."""
    lines: list[str] = []
    for raw in setting.comments or ():
        body = raw.strip()
        if body.startswith("--"):
            body = body[2:].strip()
        if not body or body.startswith("@gui"):
            continue
        lines.append(body)
    if setting.inline_comment:
        comment = setting.inline_comment.strip()
        if comment.startswith("--"):
            comment = comment[2:].strip()
        if comment:
            lines.append(comment)
    return "\n".join(lines).strip()


def _choice_literal(value: str, kind: str) -> str:
    if kind == "string":
        return _lua_quote(value)
    return value


def _known_choices(entries: Iterable[tuple[str, str]]) -> list[Choice]:
    return [Choice(display, _choice_literal(display, kind)) for display, kind in entries]


def _prose_choices(setting: Setting) -> list[Choice]:
    """Quoted and pipe-delimited choice tokens named by a choice-help description."""
    text = _choice_description(setting)
    if not text:
        return []
    lowered = text.casefold()
    if not any(hint in lowered for hint in _PROSE_CHOICE_HINTS):
        return []
    choices: list[Choice] = []

    def add(display: str, literal: str) -> None:
        if any(existing.display.casefold() == display.casefold() for existing in choices):
            return
        choices.append(Choice(display, literal))

    for match in _QUOTED_CHOICE_RE.finditer(text):
        display = match.group(1) if match.group(1) is not None else match.group(2)
        add(display, _lua_quote(display))
    for line in text.splitlines():
        if "|" not in line:
            continue
        value_text = line[line.index(":") + 1:] if ":" in line else line
        for part in value_text.split("|"):
            token = part.strip().rstrip(".")
            if token.lower() in ("true", "false"):
                add(token.lower(), token.lower())
            elif (len(token) >= 2 and token[0] in ('"', "'") and token[-1] == token[0]):
                display = _decode_short_string(token)
                add(display, _lua_quote(display))
    return choices


def _lua_quote(value: str) -> str:
    out = ['"']
    for char in value:
        if char == "\\":
            out.append("\\\\")
        elif char == '"':
            out.append('\\"')
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif ord(char) < 32 or ord(char) == 127:
            out.append(f"\\{ord(char):03d}")
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def _lua_gui_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _render_value(value: Any) -> str:
    if value is None:
        return "nil"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("a Lua number cannot be NaN or infinity")
        text = repr(value)
        return text
    if isinstance(value, str):
        return _lua_quote(value)
    if isinstance(value, Mapping):
        parts = []
        for key, item in value.items():
            if isinstance(key, int) and not isinstance(key, bool):
                parts.append(f"[{key}] = {_render_typed_value(item, None)}")
            elif isinstance(key, str):
                parts.append(f"[{_lua_quote(key)}] = {_render_typed_value(item, None)}")
            else:
                raise UnsupportedEditError(f"cannot render table key {key!r}")
        return "{ " + ", ".join(parts) + " }"
    if isinstance(value, (list, tuple)):
        return "{ " + ", ".join(_render_typed_value(item, None) for item in value) + " }"
    raise UnsupportedEditError(f"cannot render value of type {type(value).__name__}")


def _render_typed_value(value: Any, declared_type: str | None) -> str:
    kind = (declared_type or "").strip().lower()
    if kind == "number":
        if isinstance(value, str):
            try:
                value = _number_value(value.strip())
            except ValueError as ex:
                raise ValueError(f"{value!r} is not a number") from ex
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{value!r} is not a number")
        return _render_value(value)
    if kind == "boolean":
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("true", "false"):
                value = lowered == "true"
            else:
                raise ValueError(f"{value!r} is not a boolean")
        if not isinstance(value, bool):
            raise ValueError(f"{value!r} is not a boolean")
        return _render_value(value)
    if kind == "string":
        if not isinstance(value, str):
            value = str(value)
        return _lua_quote(value)
    return _render_value(value)


def _value_from_valid_literal(literal: str, current_type: str) -> Any:
    """Decode a choice literal by its own Lua token shape, falling back to the current type."""
    text = literal.strip()
    lowered = text.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
        return _decode_short_string(text)
    if current_type == "boolean":
        raise ValueError(f"{literal!r} is not a boolean literal")
    if current_type == "number":
        try:
            return _number_value(text)
        except ValueError as ex:
            raise ValueError(f"{literal!r} is not a number literal") from ex
    if current_type == "string":
        return literal
    try:
        return _number_value(text)
    except ValueError:
        return literal


def _render_array_item(value: Any, fields: list[FieldSpec]) -> str:
    if value is None and fields:
        return "nil"
    return _render_value(value)


def _render_field_table_row(value: Any, fields: list[FieldSpec]) -> str:
    specs = fields
    if isinstance(value, Mapping):
        ordered = []
        seen = set()
        for spec in specs:
            if spec.name in value:
                ordered.append((spec.name, value[spec.name], spec.type))
                seen.add(spec.name)
        for name, item in value.items():
            if name not in seen:
                ordered.append((str(name), item, None))
        parts = [f"{name} = {_render_typed_value(item, kind)}"
                 for name, item, kind in ordered]
        return "{ " + ", ".join(parts) + " }"
    if isinstance(value, (list, tuple)) and specs and len(value) <= len(specs):
        parts = [f"{spec.name} = {_render_typed_value(item, spec.type)}"
                 for spec, item in zip(specs, value)]
        return "{ " + ", ".join(parts) + " }"
    raise UnsupportedEditError(
        "a fieldTable row value must be a mapping of field name to value")


# -- syntax check ----------------------------------------------------------

_LUA51_RUNTIME: Any = None
_LUA51_ERROR: str | None = None
_LUA51_PROBED = False
# One Lua state cannot be used from two threads at once; the syntax check runs in a worker.
_LUA51_LOCK = threading.Lock()


def _lua51_runtime() -> Any:
    global _LUA51_RUNTIME, _LUA51_ERROR, _LUA51_PROBED
    if not _LUA51_PROBED:
        _LUA51_PROBED = True
        try:
            import lupa.lua51 as lua51  # type: ignore[import-not-found]
            _LUA51_RUNTIME = lua51.LuaRuntime(unpack_returned_tuples=True)
        except Exception as ex:  # pragma: no cover - depends on the environment
            _LUA51_ERROR = f"lupa.lua51 is unavailable: {ex}"
    return _LUA51_RUNTIME


def check_syntax(text: str) -> SyntaxResult:
    """Compile *text* with Lua 5.1 without executing it.

    Uses ``lupa.lua51`` when installed (the bot's requirements pin lupa), whose parser is the
    Lua 5.1 dialect DCS runs. The check is syntax only: it does not execute the chunk and does
    not know Foothold's globals or semantics. When the compiler is unavailable the check
    fails closed.
    """
    with _LUA51_LOCK:
        runtime = _lua51_runtime()
        if runtime is None:
            return SyntaxResult(
                ok=False,
                error=_LUA51_ERROR or "lupa.lua51 is unavailable",
                mechanism="unavailable",
            )
        try:
            runtime.compile(text)
        except Exception as ex:
            return SyntaxResult(ok=False, error=str(ex), mechanism="lupa.lua51")
    return SyntaxResult(ok=True, error=None, mechanism="lupa.lua51")


def parse(text: str) -> ConfigDocument:
    """Parse Foothold ``Config.lua`` *text* into a :class:`ConfigDocument`."""
    return ConfigDocument.parse(text)
