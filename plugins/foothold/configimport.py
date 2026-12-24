"""Merge published Config defaults with each destination's existing values."""

from __future__ import annotations

import re

from . import configdoc, configrules

_SCALARS = {"boolean", "number", "string"}
_STRING = r'''(?:"(?:[^"\\\r\n]|\\.)*"|'(?:[^'\\\r\n]|\\.)*')'''
_KEY = rf"\[(?:{_STRING}|\d+)\]"
_LITERAL = rf"(?:true|false|-?\d+(?:\.\d+)?|{_STRING})"
_TABLE = re.compile(r"^[A-Za-z_]\w*\s*=\s*\{\s*(?:--.*)?$")
_ASSIGNMENT = re.compile(rf"^[A-Za-z_]\w*\s*=\s*{_LITERAL}\s*(?:--.*)?$")


def _repair_row(line: str) -> tuple[str, str]:
    """Only recognize complete, literal rows. Leave expressions and prose alone."""
    code = line.strip()
    if not code or code.startswith("--"):
        return line, ""
    # Paired typographic quotes around a key or a list item.
    code = re.sub(r'^(\[?)“([^"“”\\]+)”', r'\1"\2"', code)
    code = re.sub(r"^(\[?)‘([^'‘’\\]+)’", r"\1'\2'", code)
    code = re.sub(r"^(-)\s+(?=[\"'])", "-- ", code)
    code = re.sub(r'^([\w .:/+-]+)",(?=\s*(?:--|$))', r'"\1",', code)
    code = re.sub(r'^"([\w .:/+-]+),(?=\s*(?:--|$))', r'"\1",', code)
    code = re.sub(rf"^({_KEY})\s+(?={_LITERAL})", r"\1 = ", code)
    tokens = configdoc._tokenize(code)
    end = next((t.start for t in tokens if t.kind == "COMMENT"), len(code))
    body = code[:end].rstrip()
    tail = code[len(body):]
    if not body:
        return line.replace(line.strip(), code, 1), ""
    # Match the entire line before inserting separators, including same-line items.
    atom = rf"{_KEY}\s*=\s*{_LITERAL}" if body.startswith("[") else _STRING
    fields = list(re.finditer(atom, body))
    if not fields or fields[0].start() or body[fields[-1].end():].strip() not in ("", ",", ";", ",,"):
        return line, ""
    for left, right in reversed(list(zip(fields, fields[1:]))):
        gap = body[left.end():right.start()]
        if gap.strip() in (",", ";"):
            continue
        if gap.strip() not in ("", ",,"):
            return line, ""
        body = body[:left.end()] + "," + gap.replace(",", "") + body[right.start():]
    if body.endswith(",,"):
        body = body[:-1]
    return line.replace(line.strip(), body + tail, 1), body


def _repair_tables(text: str) -> str:
    """Try local formatting repairs in Config tables, only after Lua rejected the input."""
    lines = configdoc._split_lines(text)
    sections = configdoc._parse_sections(lines)
    if not sections:
        return text
    protected = set()
    for token in configdoc._tokenize(text):
        if token.kind in ("STRING", "COMMENT") and "\n" in token.value:
            protected.update(range(token.line, token.line + token.value.count("\n") + 1))
    depth = 0
    previous = None
    eol = "\r\n" if "\r\n" in text else "\n"
    for i in range(sections[0].start_line, len(lines)):
        line = lines[i]
        if i in protected:
            previous = None
            continue
        content = configdoc._line_body(line)
        starts_table = _TABLE.fullmatch(content)
        if (starts_table and depth <= 1) or (depth == 1 and _ASSIGNMENT.fullmatch(content)):
            if depth == 1:
                # Close before the next setting, including its GUI metadata and section heading.
                pos = i
                while pos and (not lines[pos - 1].strip() or lines[pos - 1].startswith("--")):
                    if re.match(r"""^--\s*["'\[]""", lines[pos - 1]):
                        break
                    pos -= 1
                lines[pos] = "}" + eol + lines[pos]
            depth, previous = (1 if starts_table else 0), None
            continue
        if not depth or not line.strip() or line.lstrip().startswith("--"):
            continue
        if depth == 1:
            line, body = _repair_row(line)
            lines[i] = line
            if line.lstrip().startswith("--"):
                continue
            if body and previous is not None:
                row, end = previous
                lines[row] = lines[row][:end] + "," + lines[row][end:]
            previous = None
            if body and not body.endswith((",", ";")):
                previous = (i, len(line) - len(line.lstrip()) + len(body))
        for token in configdoc._tokenize(line):
            depth += (token.kind == "{") - (token.kind == "}")
    return "".join(lines)


def read_config(text: str) -> configdoc.ConfigDocument:
    """Validate the input before extracting preferences. Never execute a Config."""
    if "\x00" in text or text.startswith("\x1b"):
        raise ValueError("Invalid mission Config.")
    syntax = configdoc.check_syntax(text)
    if not syntax.ok:
        repaired = _repair_tables(text)
        if repaired == text or not configdoc.check_syntax(repaired).ok:
            raise ValueError(syntax.error)
        text = repaired
    return configdoc.parse(text)


def merge(source: configdoc.ConfigDocument, current: configdoc.ConfigDocument, *,
          clean: configdoc.ConfigDocument | None = None) -> str:
    """Use the source's layout and metadata, applying compatible destination preferences."""
    edits = []
    values = {s.key: str(s.value) for s in current.settings if s.value_type in _SCALARS}
    for setting in source.settings:
        previous = current.settings_by_key.get(setting.key)
        if not setting.section or source.settings_by_key[setting.key] is not setting:
            continue
        policy = (setting.gui.install_policy or "").casefold()
        if policy == "forcevalue" or setting.key in configdoc.INTERNAL_SETTINGS:
            continue
        if setting.value_type in _SCALARS:
            if previous and previous.value_type in _SCALARS and _keeps_choice(setting, previous):
                edits.append((setting.value_start, setting.value_end, configdoc._render_value(previous.value)))
            continue
        new_items = setting.gui.get("newItemPolicy", "").casefold()
        hold_new = (setting.string_list is not None and new_items == "commentwhenvisible"
                    and configrules.is_visible(setting.gui, values))
        if previous is None:
            if hold_new:
                edits.append((setting.value_start, setting.value_end, _bucket(source, setting, None)))
            continue
        if setting.table is None or previous.table is None or setting.raw_value == previous.raw_value:
            continue
        baseline = clean.settings_by_key.get(setting.key) if clean else None
        if policy == "keeptable" and not hold_new:
            value = previous.raw_value
            if setting.string_list and previous.string_list and (setting.gui.editor or "").casefold() == "bucket":
                value = _bucket(source, setting, previous)
            edits.append((setting.value_start, setting.value_end, value))
        elif setting.string_list is not None and previous.string_list is not None:
            use_defaults = (new_items == "useincomingdefault" and policy == "mergerows"
                            and (setting.gui.editor or "").casefold() == "bucket")
            if hold_new or use_defaults:
                value = _bucket(source, setting, previous, baseline, use_defaults=use_defaults)
                edits.append((setting.value_start, setting.value_end, value))
            elif policy != "replacetable":
                # Ordinary mergeRows starts with the incoming list and adds active player items.
                active = {item.value for item in setting.string_list.active}
                extra = []
                for item in previous.string_list.active:
                    if item.value not in active:
                        active.add(item.value)
                        comment = f" -- {item.comment}" if item.comment else ""
                        extra.append(f"    {configdoc._lua_quote(item.value)},{comment}")
                if extra:
                    edits.extend(_append_rows(source, setting, extra))
        else:
            edits.extend(_table_edits(source, setting, previous, merge_rows=policy == "mergerows", baseline=baseline))

    text = source._replace_spans(edits)
    merged = configdoc.parse(text)
    if "Era" not in merged or merged.setting("Era").value_type != "string":
        return text
    defaults = configrules.era_default_changes(merged, merged.setting("Era").value)
    old_rows = {setting.key: {row.key for row in setting.table.rows}
                for setting in current.settings if setting.table is not None}
    added_defaults = {key: value for key, value in defaults.items() if key[1] not in old_rows.get(key[0], ())}
    # Legacy SAM switches take priority over era defaults only for newly introduced rows.
    # An existing explicit row remains the player's choice.
    legacy = configrules.untick_changes(merged, {}, values, set(), added_defaults)
    added_defaults.update({key: value for key, value in legacy.items() if key[1] not in old_rows.get(key[0], ())})
    if added_defaults:
        text = merged.set_table_row_values(added_defaults, validate=False)
        merged = configdoc.parse(text)
    return _migrate_escorts(merged)


def _migrate_escorts(doc: configdoc.ConfigDocument) -> str:
    setting = doc.settings_by_key.get("EscortTypeByPlayerType")
    if not setting or not setting.table or not setting.gui.tuple_choices:
        return doc.text
    # Resolve dynamic choices only after the new CAP rows have their era defaults.
    values = {s.key: str(s.value) for s in doc.settings if s.value_type in _SCALARS}
    columns = configrules.escort_choices(doc, values)
    if [col["source"] for col in columns] != ["BlueCapPlaneEnabled", "RedCapPlaneEnabled"]:
        return doc.text
    edits = []
    for row in setting.rows:
        if not isinstance(row.value, list) or not row.value or not isinstance(row.value[0], bool):
            continue
        choices = row.value.copy()
        if len(choices) == 4 and (choices[2] is None or type(choices[2]) in (int, float)):
            del choices[2]  # The old third field was altitude.
        for column in columns:
            index = column["index"] - 1
            if not column["default"] or (index < len(choices) and isinstance(choices[index], str)):
                continue
            while len(choices) <= index:
                choices.append(None)
            choices[index] = column["default"]
        if choices != row.value:
            edits.append((row.value_start, row.value_end, configdoc._render_value(choices)))
    return doc._replace_spans(edits) if edits else doc.text


def additions(previous: configdoc.ConfigDocument, saved: configdoc.ConfigDocument) -> dict[str, list[str]]:
    """Compare final identifiers, never positions, labels or changed values."""
    added = {}
    for key, setting in saved.settings_by_key.items():
        if not setting.section or setting.gui.testing or key in configdoc.INTERNAL_SETTINGS or setting.raw_fallback:
            continue
        old = previous.settings_by_key.get(key)
        if old is None:
            added[key] = []  # Whole setting.
        elif setting.string_list and old.string_list:
            known = {item.value for item in old.string_list.active + old.string_list.commented}
            fresh = [item.value for item in setting.string_list.active + setting.string_list.commented
                     if item.value not in known]
            if fresh:
                added[key] = fresh
        elif setting.table and old.table:
            known = {row.key for row in old.rows}
            fresh = [str(row.key) for row in setting.rows if row.key_kind != "array" and row.key not in known]
            if fresh:
                added[key] = fresh
    return added


def _keeps_choice(setting: configdoc.Setting, previous: configdoc.Setting) -> bool:
    if setting.value_type != previous.value_type:
        # A mixed choice such as false | true | "random" may change the default's Lua type.
        literal = configdoc._render_value(previous.value)
        return any(choice.literal == literal for choice in setting.effective_choices)
    if setting.value == previous.value:
        return False
    choices = setting.effective_choices
    return not choices or any(configdoc._value_from_valid_literal(choice.literal, setting.value_type) == previous.value
                              for choice in choices)


def _bucket(source, setting, previous, baseline=None, *, use_defaults=False) -> str:
    current = previous.string_list if previous else None
    incoming = setting.string_list
    items = sorted(current.active + current.commented, key=lambda item: item.line) if current else []
    seen = {item.value for item in items}
    if baseline and baseline.string_list:
        # A player may have removed an entry entirely rather than commenting it.
        seen.update(item.value for item in baseline.string_list.active + baseline.string_list.commented)
    fresh = sorted(incoming.active + incoming.commented, key=lambda item: item.line)
    indent = (fresh or items)[0].indent if fresh or items else "    "
    lines = ["{"]
    selected = [(item, not item.active) for item in items]
    for item in fresh:
        if item.value not in seen:
            selected.append((item, not (use_defaults and item.active)))
            seen.add(item.value)
    for item, commented in selected:
        marker = "-- " if commented else ""
        comment = f" -- {item.comment}" if item.comment else ""
        lines.append(f"{indent}{marker}{configdoc._lua_quote(item.value)},{comment}")
    lines.append("}")
    return source.eol.join(lines)


def _table_edits(source, setting, previous, *, merge_rows: bool, baseline=None) -> list:
    old_rows = {row.key: row for row in previous.table.rows if row.key_kind != "array"}
    known = {row.key for row in setting.table.rows}
    # For duplicate keys, rebuild the clean table and keep the last player value once.
    # A normal replacement still drops retired keys.
    duplicate = (len(old_rows) < len(previous.table.rows) and bool(known)
                 and len(known) == len(setting.table.rows)
                 and all(row.key_kind != "array" and row.value_type in _SCALARS
                         for table in (previous.table, setting.table) for row in table.rows))
    if duplicate and baseline and baseline.table:
        original = {row.key: row.value_raw for row in baseline.table.rows}
        old_rows = {key: row for key, row in old_rows.items() if original.get(key) != row.value_raw}
    edits = []
    for row in setting.table.rows:
        old = old_rows.get(row.key)
        if row.key_kind == "array" or old is None or old.value_type != row.value_type:
            continue
        if row.value_type in _SCALARS and row.value != old.value:
            edits.append((row.value_start, row.value_end, source.render_row_value(row, old.value)))
        if (setting.key == "EscortTypeByPlayerType" and not row.cells and row.value != old.value
                and isinstance(row.value, list) and isinstance(old.value, list)
                and (len(old.value) == len(row.value) or (setting.gui.tuple_choices and 1 <= len(old.value) <= 4))
                and old.value and isinstance(old.value[0], bool)
                and all(item is None or isinstance(item, (str, bool, int, float)) for item in old.value[1:])):
            edits.append((row.value_start, row.value_end, configdoc._render_value(old.value)))
        for key, cell in row.cells.items():
            prior = old.cells.get(key)
            if prior is not None and cell.accepts(prior) and prior.value != cell.value:
                edits.append((cell.value_start, cell.value_end, configdoc._render_value(prior.value)))
    if not merge_rows and not duplicate:
        return edits
    added = [row for key, row in old_rows.items() if key not in known and row.value_type in _SCALARS | {"table"}]
    if not added:
        return edits
    lines = []
    for row in added:
        # Keep a custom row's annotations with its literal value.
        lines.extend("    " + line.strip() for line in row.comments if line.strip().startswith("--"))
        comment = f" -- {row.comment}" if row.comment else ""
        lines.append(f"    {row.raw_key} = {row.value_raw},{comment}")
    edits.extend(_append_rows(source, setting, lines))
    return edits


def _append_rows(source, setting, lines):
    edits = []
    close = setting.value_end - 1
    addition = source.eol + source.eol.join(lines) + source.eol
    if setting.table.rows:
        last = setting.table.rows[-1]
        tail = source.text[last.value_end:close].split("--", 1)[0].strip()
        if not tail.startswith((",", ";")):
            if last.value_end == close:
                addition = "," + addition
            else:
                edits.append((last.value_end, last.value_end, ","))
    edits.append((close, close, addition))
    return edits

