"""Merge published Config defaults with each destination's existing values."""

from __future__ import annotations

from . import configdoc, configrules

_SCALARS = {"boolean", "number", "string"}


def merge(source: configdoc.ConfigDocument, current: configdoc.ConfigDocument) -> str:
    """Use the source's layout and metadata, applying compatible destination preferences."""
    edits = []
    values = {s.key: str(s.value) for s in current.settings if s.value_type in _SCALARS}
    for setting in source.settings:
        previous = current.settings_by_key.get(setting.key)
        if (not setting.section or source.settings_by_key[setting.key] is not setting
                or previous is None or setting.value_type != previous.value_type):
            continue
        policy = (setting.gui.install_policy or "").casefold()
        if policy == "forcevalue" or setting.key in configdoc.INTERNAL_SETTINGS:
            continue
        if setting.value_type in _SCALARS:
            if _keeps_choice(setting, previous):
                edits.append((setting.value_start, setting.value_end, configdoc._render_value(previous.value)))
            continue
        if setting.table is None or previous.table is None or setting.raw_value == previous.raw_value:
            continue
        hold_new = (setting.string_list is not None and setting.gui.get("newItemPolicy") == "commentWhenVisible"
                    and configrules.is_visible(setting.gui, values))
        if policy == "keeptable" and not hold_new:
            edits.append((setting.value_start, setting.value_end, previous.raw_value))
        elif setting.string_list is not None and previous.string_list is not None:
            if policy != "replacetable":
                edits.append((setting.value_start, setting.value_end, _bucket(source, setting, previous, hold_new)))
        else:
            edits.extend(_table_edits(source, setting, previous, merge_rows=policy == "mergerows"))

    text = source._replace_spans(edits)
    merged = configdoc.parse(text)
    if "Era" not in merged or merged.setting("Era").value_type != "string":
        return text
    defaults = configrules.era_default_changes(merged, merged.setting("Era").value)
    old_rows = {setting.key: {row.key for row in setting.table.rows}
                for setting in current.settings if setting.table is not None}
    added_defaults = {key: value for key, value in defaults.items() if key[1] not in old_rows.get(key[0], ())}
    return merged.set_table_row_values(added_defaults, validate=False) if added_defaults else text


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
    if setting.value == previous.value:
        return False
    choices = setting.effective_choices
    return not choices or any(configdoc._value_from_valid_literal(choice.literal, setting.value_type) == previous.value
                              for choice in choices)


def _bucket(source, setting, previous, comment_new: bool) -> str:
    current = previous.string_list
    incoming = setting.string_list
    items = sorted(current.active + current.commented, key=lambda item: item.line)
    seen = {item.value for item in items}
    fresh = sorted(incoming.active + incoming.commented, key=lambda item: item.line)
    indent = (fresh or items)[0].indent if fresh or items else "    "
    lines = ["{"]
    selected = [(item, not item.active) for item in items]
    for item in fresh:
        if item.value not in seen:
            selected.append((item, comment_new or not item.active))
            seen.add(item.value)
    for item, commented in selected:
        marker = "-- " if commented else ""
        comment = f" -- {item.comment}" if item.comment else ""
        lines.append(f"{indent}{marker}{configdoc._lua_quote(item.value)},{comment}")
    lines.append("}")
    return source.eol.join(lines)


def _table_edits(source, setting, previous, *, merge_rows: bool) -> list:
    old_rows = {row.key: row for row in previous.table.rows if row.key_kind != "array"}
    known = {row.key for row in setting.table.rows}
    edits = []
    for row in setting.table.rows:
        old = old_rows.get(row.key)
        if row.key_kind == "array" or old is None or old.value_type != row.value_type:
            continue
        if row.value_type in _SCALARS and row.value != old.value:
            edits.append((row.value_start, row.value_end, source.render_row_value(row, old.value)))
        if (setting.key == "EscortTypeByPlayerType" and not row.cells and row.value != old.value
                and isinstance(row.value, list) and isinstance(old.value, list)
                and len(old.value) == len(row.value) and old.value and isinstance(old.value[0], bool)
                and all(item is None or isinstance(item, str) for item in old.value[1:])):
            edits.append((row.value_start, row.value_end, configdoc._render_value(old.value)))
        for key, cell in row.cells.items():
            prior = old.cells.get(key)
            if prior is not None and cell.accepts(prior) and prior.value != cell.value:
                edits.append((cell.value_start, cell.value_end, configdoc._render_value(prior.value)))
    if not merge_rows:
        return edits
    added = [row for key, row in old_rows.items() if key not in known and row.value_type in _SCALARS | {"table"}]
    if not added:
        return edits
    close = setting.value_end - 1
    lines = []
    for row in added:
        # Keep a custom row's annotations with its literal value.
        lines.extend("    " + line.strip() for line in row.comments if line.strip().startswith("--"))
        comment = f" -- {row.comment}" if row.comment else ""
        lines.append(f"    {row.raw_key} = {row.value_raw},{comment}")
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

