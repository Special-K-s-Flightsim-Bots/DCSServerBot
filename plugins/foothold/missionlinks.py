"""Resource IDs belong to one MIZ. Resolve the player's script slots by filename."""
import re
from copy import deepcopy


_KEY = re.compile(r"ResKey_Action_[0-9]+")
_CALL = re.compile(r'a_do_script_file\(getValueResourceByKey\(\\"(ResKey_Action_[0-9]+)\\"\)\);')


def script_keys(refs, scripts):
    by_name = {v.casefold(): k for k, v in scripts.items()}
    keys = {}
    for local, filename in refs.items():
        key = by_name.get(filename.casefold())
        if key is not None:
            if key in keys or not _KEY.fullmatch(local) or filename != scripts[key]:
                raise ValueError("Changed or ambiguous script binding.")
            keys[key] = local
    if len(keys) != len(scripts):
        raise ValueError("Missing mission script.")
    return keys


def normalized(doc, keys):
    """Compare using author IDs without editing any player text or custom rules."""
    if not keys or all(k == v for k, v in keys.items()):
        return doc
    inverse = {v: k for k, v in keys.items()}
    result = {**doc, "trig": dict(doc["trig"]), "trigrules": deepcopy(doc["trigrules"])}
    compiled = result["trig"]["actions"] = dict(doc["trig"]["actions"])
    seen = set()

    def resolve(key):
        if key not in inverse:
            raise ValueError("Original script trigger has an unknown key.")
        return inverse[key]

    for index, rule in result["trigrules"].items():
        for action in rule["actions"].values():
            if action.get("predicate") == "a_do_script_file":
                action["file"] = resolve(action["file"])
                seen.add(action["file"])
        if index in compiled:
            compiled[index] = _CALL.sub(lambda m: m[0].replace(m[1], resolve(m[1])), compiled[index])
    if not all(k == v or k in seen for k, v in keys.items()):
        raise ValueError("Unbound mission script.")
    return result


def audio(name):
    return re.fullmatch(r'l10n/DEFAULT/[^/\\:\x00-\x1f]+\.(?:ogg|wav)', name, re.ASCII | re.IGNORECASE)


def _check(ok):
    if not ok:
        raise ValueError("Unverified mission script change.")


def release_files(before, after, scripts, keys, moose):
    """Derive destinations from the pinned target MIZ, never from a player's extra files."""
    incoming = {}
    used = set()
    names = {name.casefold() for name in before.values()}
    for key, name in before.items():
        dest = keys.get(key, key)
        _check(dest not in used and dest in after)
        used.add(dest)
        if key in scripts:
            incoming[key] = after[dest]
            if name != after[dest]:
                _check(name not in ("Foothold Config.lua", "Foothold Config WW2.lua"))
        else:
            _check(name == after[dest] and not name.lower().endswith(".lua"))
    added = {k: v for k, v in after.items() if k not in used}
    _check(len(incoming) + len(added) <= 256)
    if moose:
        _check(incoming[moose] == "Moose_Foothold.lua")
    for key, name in [*incoming.items(), *added.items()]:
        if key in added or name != scripts[key]:
            _check(_KEY.fullmatch(key) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. ()-]{0,245}\.lua", name)
                   and name.casefold() not in names and name.casefold() not in ("foothold config.lua", "foothold config ww2.lua"))
            names.add(name.casefold())
    return incoming, added


def call(key):
    return f'a_do_script_file(getValueResourceByKey(\\"{key}\\"));'


def release_actions(a, b, raw, added, required):
    # Strip only validated new loads for the existing author-to-author comparison.
    # Keep the new load order and any standalone rule literal for the copy.
    result, pending = [], set(added)
    old, rules, trig = a["trigrules"], b["trigrules"], b["trig"]
    last = max(old, default=0)
    for i in sorted(rules):
        row = rules[i]
        actions = row["actions"]
        ordered = [actions[j] for j in sorted(actions)]
        loads = [v["file"] for v in ordered if v["predicate"] == "a_do_script_file"]
        if not (set(loads) & (required | added.keys())):
            continue
        compiled = trig["actions"][i]
        _check(all(call(k) in compiled for k in loads))
        required.difference_update(loads)
        if not (set(loads) & added.keys()):
            continue
        prefix = "".join(map(call, loads))
        _check(len(loads) == len(actions) and all(len(v) == 2 for v in ordered)
               and sorted(actions) == list(range(1, len(actions)+1)) and compiled.startswith(prefix))
        for key in loads:
            if key in added:
                _check(key in pending)
                pending.remove(key)
        if i in old:
            keep = [v for v in ordered if v["file"] not in added]
            row["actions"] = dict(enumerate(keep, 1))
            trig["actions"][i] = "".join(call(v["file"]) for v in keep) + compiled[len(prefix):]
            result.append((i, loads, None))
            continue
        last += 1
        _check(i == last and set(loads) <= added.keys() and row["eventlist"] == ""
               and row.keys() <= {"predicate", "comment", "rules", "eventlist", "actions", "colorItem"})
        once = row["predicate"] == "triggerOnce"
        field, condition = "funcStartup", "return(true)"
        if once:
            seconds = row["rules"][1]["seconds"]
            _check(type(seconds) is int and seconds > 0 and row["rules"] == {1: {"predicate":"c_time_after", "seconds":seconds}})
            field, condition = "func", f"return(c_time_after({seconds}) )"
            prefix += f" mission.trig.func[{i}]=nil;"
        else:
            _check(row["predicate"] == "triggerStart" and not row["rules"])
        _check(compiled == prefix and trig["flag"][i] is True and trig["conditions"][i] == condition
               and trig[field][i] == f"if mission.trig.conditions[{i}]() then mission.trig.actions[{i}]() end")
        for name in ("actions", "flag", "conditions", field):
            del trig[name][i]
        del rules[i]
        result.append((i, loads, raw[row.start:row.end]))
    _check(not pending and not required)
    return tuple(result)


def splice(data, edits):
    start, chunks = 0, []
    for i, j, block in sorted(edits, key=lambda e: e[0]):
        _check(start <= i <= j <= len(data))
        chunks.extend((data[start:i], block))
        start = j
    return b"".join([*chunks, data[start:]])


def insert_scripts(raw, plan, slots, added, parse):
    doc = parse(raw)
    rules, trig = doc["trigrules"], doc["trig"]
    keys = plan.rule.change["layout"]["keys"]
    local = {keys.get(k, k): v for k, v in slots.items()}
    local.update(added)
    edits = []

    def insert(table, index, literal, value):
        _check(index not in table)
        table[index] = value
        edits.append((table.start+1, table.start+1, b"\n[%d] = " % index + literal + b","))

    def string(field, index, value):
        insert(trig[field], index, b'"' + value.encode() + b'"', value)

    for i, loads, row in plan.new_rules:
        mapped = [local[k] for k in loads]
        calls = "".join(map(call, mapped))
        if row:
            literal = re.sub(rb'(\["file"\]\s*=\s*")(ResKey_Action_[0-9]+)"',
                             lambda m: m[1]+local[m[2].decode()].encode()+b'"', row)
            rule = parse(b"mission=" + literal)
            _check([rule["actions"][j]["file"] for j in sorted(rule["actions"])] == mapped)
            insert(rules, i, literal, rule)
            once = rule["predicate"] == "triggerOnce"
            string("actions", i, calls + (f" mission.trig.func[{i}]=nil;" if once else ""))
            insert(trig["flag"], i, b"true", True)
            string("conditions", i, f'return(c_time_after({rule["rules"][1]["seconds"]}) )' if once else "return(true)")
            string("func" if once else "funcStartup", i, f"if mission.trig.conditions[{i}]() then mission.trig.actions[{i}]() end")
            continue
        actions, compiled = rules[i]["actions"], trig["actions"]
        old = "".join(call(actions[j]["file"]) for j in sorted(actions))
        _check(old and compiled[i].startswith(old))
        offset = raw.find(old.encode(), compiled.start, compiled.end)
        _check(offset >= 0 and offset == raw.rfind(old.encode(), compiled.start, compiled.end))
        edits.append((offset, offset+len(old), calls.encode()))
        compiled[i] = calls + compiled[i][len(old):]
        body = b"{" + b"".join(b'\n[%d]={["predicate"]="a_do_script_file",["file"]="%s"},' % (j,k.encode())
                               for j,k in enumerate(mapped, 1)) + b"\n}"
        edits.append((actions.start, actions.end, body))
        rules[i]["actions"] = parse(b"mission=" + body)
    highest = max(int(k.rsplit("_", 1)[1]) for k in added.values())
    counter, = re.finditer(rb'\["maxDictId"\]\s*=\s*(\d+)', raw)
    edits.append((*counter.span(1), str(highest).encode()))
    doc["maxDictId"] = highest
    result = splice(raw, edits)
    _check(parse(result) == doc)
    return result
