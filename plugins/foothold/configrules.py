"""Config rules shared by the Foothold web editor and its form handler."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .configdoc import ConfigDocument, Condition, GuiAttributes, _decode_short_string, parse_gui_line


# The desktop still supplies these defaults for older Configs.
_LEGACY_LOCKS = {
    "UseC130LoadAndUnload": Condition("WarehouseLogistics", ("true",)),
    "AllowedToCarrySupplies": Condition("WarehouseLogistics", ("true",)),
    "AllowMods": Condition("Era", ("Gulfwar", "Coldwar")),
}


_ROW_ERAS = re.compile(r"^\s*eras\s*=\s*([^;]+);", re.IGNORECASE)
_ERA_ALIASES = {
    "cold war": "coldwar",
    "gulf war": "coldwar",
    "gulfwar": "coldwar",
    "vietnamn": "vietnam",
    "vientnamn": "vietnam",
}


def _literal(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
        value = _decode_short_string(value)
    return value.casefold()


def untick_confirmation(doc: ConfigDocument, values: Mapping[str, str]) -> dict[str, list[dict]]:
    """Offer the Config's confirmation text only for a newly matching source value."""
    prompts = {}
    for table in doc.settings:
        prompt = table.gui.get("confirmUntickRowsWhen")
        if not prompt or table.table is None:
            continue
        enabled = {row.key for row in table.table.rows if row.value_type == "boolean" and row.value}
        for rule in table.gui.untick_rows_when:
            literal = _literal(rule.literal)
            if rule.key in values and values[rule.key].casefold() != literal and enabled.intersection(rule.rows):
                prompts.setdefault(rule.key, []).append({"table": table.key, "literal": literal, "text": prompt})
    return prompts


def untick_changes(doc: ConfigDocument, before: Mapping[str, str], after: Mapping[str, str],
                   approved: set[str], pending: Mapping[tuple[str, Any], bool]) -> dict[tuple[str, Any], bool]:
    """Turn off matching rows when a source changes, with opt-in for marked tables."""
    changes = {}
    for table in doc.settings:
        rules = table.gui.untick_rows_when
        if not rules or table.table is None or (table.gui.get("confirmUntickRowsWhen") and table.key not in approved):
            continue
        targets = {key for rule in rules if before.get(rule.key) != after.get(rule.key)
                   and after.get(rule.key, "").casefold() == _literal(rule.literal) for key in rule.rows}
        for row in table.table.rows:
            identity = table.key, row.key
            if row.key in targets and row.value_type == "boolean" and pending.get(identity, row.value):
                changes[identity] = False
    return changes


def _condition_keys(condition: Condition, values: Mapping[str, str]) -> tuple[str, ...]:
    alternatives = condition.alternatives
    exact = "|".join(alternatives)
    return (exact,) if exact in values else tuple(key for key in alternatives if key in values)


def _matching_source(condition: Condition, values: Mapping[str, str]) -> str | None:
    wanted = {_literal(value) for value in condition.values}
    return next((key for key in _condition_keys(condition, values) if values[key].casefold() in wanted), None)


def aircraft_rules(doc: ConfigDocument, values: Mapping[str, str]) -> dict[str, list[dict]]:
    """Expand named Config requirements once, keeping the sources for live editing."""
    targets = [setting for setting in doc.settings if setting.gui.required_sets and setting.string_list]
    if not targets:
        return {}
    sets = {}

    def conditions(gui):
        when = GuiAttributes({"visibleWhen": gui.get("requiredWhen", "")})
        return [([[key, values[key].casefold()] for key in _condition_keys(rule, values)],
                 [_literal(value) for value in rule.values]) for rule in when.visible_when]

    for token in doc.tokens:
        if token.kind != "COMMENT" or "requiredSet=" not in token.value or not token.value.lstrip().startswith("@gui"):
            continue
        gui = GuiAttributes(parse_gui_line("--" + token.value))
        if not gui.required_set:
            continue
        rules = sets.setdefault(gui.required_set, [])
        when = conditions(gui)
        if gui.required_values:
            rules.append({"items": gui.required_values, "when": when,
                          "reason": gui.get("requiredReason") or gui.get("requiredSource") or gui.required_set})
        for source in (gui.get("requiredValuesFrom") or "").split("|"):
            key, _, name = source.strip().partition(".")
            if key not in doc:
                continue
            for row in doc.setting(key).rows:
                if not row.gui.required_values or (name and str(row.key) != name):
                    continue
                identity = f"{key}.{row.key}"
                enabled = ([[identity, values[identity].casefold()]], ["true"])
                rules.append({"items": row.gui.required_values, "when": [enabled, *when, *conditions(row.gui)],
                              "reason": row.gui.get("requiredReason") or row.label or str(row.key)})
    return {target.key: [dict(rule, when=conditions(target.gui) + rule["when"])
                         for name in target.gui.required_sets for rule in sets.get(name, ())]
            for target in targets}


def required_aircraft(rules: list[dict]) -> set[str]:
    return {item for rule in rules
            if all(any(value in expected for _, value in sources) for sources, expected in rule["when"])
            for item in rule["items"]}


def editor_rule(gui: GuiAttributes, values: Mapping[str, str], *, setting_key: str = "") -> dict:
    """The browser evaluates the same authored conditions as the Config writer."""
    def describe(condition):
        return ([[key, values[key].casefold()] for key in _condition_keys(condition, values)],
                [_literal(value) for value in condition.values])

    visible = [describe(rule) for rule in gui.visible_when if rule.values
               and (len(rule.alternatives) != 1 or rule.key in values)]
    locked = [describe(rule) for rule in gui.disabled_when if rule.values]
    legacy = _LEGACY_LOCKS.get(setting_key)
    if not visible and not locked and legacy is None:
        return {}
    return {"visible": visible, "locked": locked, "legacy": describe(legacy) if legacy else None,
            "value": _literal(gui.disabled_value or "")}


def escort_columns(doc: ConfigDocument, values: Mapping[str, str]) -> list[dict]:
    """Resolve the Config's two CAP sources, their defaults, and eligible player aircraft."""
    setting = doc.setting("EscortTypeByPlayerType")
    if any(not isinstance(row.value, list) or len(row.value) not in (2, 3)
           or not isinstance(row.value[0], bool) for row in setting.rows):
        return []
    return escort_choices(doc, values)


def escort_choices(doc: ConfigDocument, values: Mapping[str, str]) -> list[dict]:
    """Resolve the incoming choice rules even while migrating old escort row layouts."""
    setting = doc.setting("EscortTypeByPlayerType")
    specs = setting.gui.tuple_choices
    if [spec.index for spec in specs] != [2, 3]:
        return []
    labels = dict(item.split(":", 1) for item in setting.gui.get("tupleChoiceLabels", "").split("|") if ":" in item)
    visible = dict(item.split(":", 1) for item in setting.gui.get("tupleChoiceVisibleWhen", "").split("|") if ":" in item)
    columns = []
    for spec in specs:
        if spec.setting not in doc or any(key not in doc or doc.setting(key).string_list is None for key in spec.sources):
            return []
        index = str(spec.index)
        gui = GuiAttributes({"visibleWhen": visible.get(index, "")})
        active = None
        for key in spec.sources:
            bucket = doc.setting(key)
            if is_visible(bucket.gui, values):
                if active is None:
                    active = set()
                active.update(item.value for item in bucket.string_list.active)
        options = []
        default = None
        for row in doc.setting(spec.setting).rows:
            if row.value_type != "boolean":
                continue
            condition = row.gui.get("choiceDefaultWhen")
            preferred = GuiAttributes({"visibleWhen": condition}) if condition else None
            if row.value and default is None and preferred and is_visible(preferred, values):
                default = row.key
            options.append({"id": row.key, "label": row.label or row.key, "checked": row.value,
                            "preferred": editor_rule(preferred, values) if preferred else None})
        columns.append({"index": spec.index, "label": labels.get(index, spec.setting),
                        "source": spec.setting, "lists": spec.sources, "options": options,
                        "rule": editor_rule(gui, values), "visible": is_visible(gui, values),
                        "active": sorted(active) if active is not None else None,
                        "default": default or next((item["id"] for item in options if item["checked"]), None)})
    return columns


def is_visible(gui: GuiAttributes, values: Mapping[str, str]) -> bool:
    for condition in gui.visible_when:
        if not condition.values:
            continue
        if len(condition.alternatives) == 1 and condition.key not in values:
            # Desktop ignores an absent single visibility source when opening an old Config.
            continue
        if _matching_source(condition, values) is None:
            return False
    return True


def matching_locks(gui: GuiAttributes, values: Mapping[str, str],
                   *, setting_key: str = "") -> list[tuple[str, tuple[str, ...]]]:
    legacy = _LEGACY_LOCKS.get(setting_key)
    if legacy is not None and (source := _matching_source(legacy, values)) is not None:
        return [(source, legacy.values)]

    matches = []
    for condition in gui.disabled_when:
        if not condition.values:
            continue
        source = _matching_source(condition, values)
        if source is None:
            return []
        matches.append((source, condition.values))
    return matches


def displayed_boolean(value: bool, gui: GuiAttributes, *, locked: bool, row: bool = False) -> bool:
    if locked:
        literal = (gui.disabled_value or "").strip().casefold()
        if literal == "false":
            return False
        if literal == "true" and not row:
            return True
    return value


def _normalized_era(value: str) -> str:
    name = _literal(value).strip()
    return _ERA_ALIASES.get(name, name)


def era_default_changes(doc: ConfigDocument, era: str, *, original: ConfigDocument | None = None
                        ) -> dict[tuple[str, Any], bool]:
    selected = _normalized_era(era)
    if not selected:
        return {}

    changes = {}
    for setting in doc.settings:
        if setting.table is None or not setting.gui.confirm_set_rows_by_era:
            continue
        if original is not None:
            previous = {row.key: row.value for row in original.setting(setting.key).table.rows
                        if row.value_type == "boolean"}
        for row in setting.table.rows:
            if row.value_type != "boolean":
                continue
            if original is not None and previous.get(row.key) is not row.value:
                # A row edited or added in this form keeps its explicit value.
                continue
            match = _ROW_ERAS.match(row.comment or "")
            if not match:
                continue
            eras = {_normalized_era(item) for item in re.split(r"[|,]", match.group(1))}
            eras.discard("")
            enabled = selected in eras
            if eras and enabled != row.value:
                changes[setting.key, row.key] = enabled
    return changes
