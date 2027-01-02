# Anticheat plugin

Behavioural cheat detection for DCS servers. It samples every player aircraft from the mission
environment, evaluates the samples against physics and event-correlation rules, and stores what
it finds as evidence for a human to review.

**It never sanctions anybody.** There is no automatic ban, kick or score change in this plugin:
a finding is a row, an alert and a review flag. The decision is a person's.

## What it detects

| Detector | Severity | Rule |
|---|---|---|
| `fuel` | critical | fuel rises in the air by more than the gauge-noise floor (1 % of capacity) with no tanker contact, ground refuel or new aircraft to explain it |
| `fuel_flatline` | statistical | fuel does not move at all while the aircraft is flying, or fails to decrease by a meaningful amount over 5 min of flight (a sawtooth of sub-floor top-ups), above the 5 % glide floor, unless its engines are shut down |
| `envelope` | critical / statistical | a turn rate implying a load factor above the DCS airframe limit, sustained, or a true airspeed above the DCS airframe speed limit; a marginal overspeed is statistical and escalates on repetition |
| `displacement` | critical | a position jump larger than the sample interval can plausibly cover |
| `gun_range` | critical | a gun hit beyond the configured maximum range |
| `hit_without_shot` | critical | a missile, rocket or bomb hit by a player with no `S_EVENT_SHOT` event at all in the session |
| `injected_spawn` | critical | `S_EVENT_BIRTH` events with no initiator at all, or a weapon whose owner byte does not match the player in the firing unit on `S_EVENT_SHOT`, `S_EVENT_HIT` or `S_EVENT_KILL`: objects created outside the mission |
| `unlimited_weapons` | critical | an ammo count that rises in the air above the takeoff baseline, or more shot events of a weapon than the loadout carried |
| `immortal` | statistical | `min_hits` landed hits within `window_s` whose damage-meter drop was less than `min_damage` each (defaults: 1 hit, 1 % of initial hit points) |
| `allowed_weapons` | statistical | a carried or fired weapon typeName that the aircraft type's own DCS loadout data does not allow and the owner has not exempted for that aircraft type |

Guns are excluded from the hit-without-shot rule on purpose: a burst does not raise one shot
event per round, so an unmatched gun hit is normal. Gun reach is covered by its own rule.

### Envelope

The envelope detector has two rules, both driven by the DCS aircraft descriptor
(`unit:getDesc()`), which the mission sampler ships once per aircraft type. The descriptor
carries `NyMax` (design load factor limit, g) and `speedMax`, `speedMax0`, `speedMax10K`
(maximum true airspeed in m/s). These are the same numbers DCS uses for its AI.

The load factor implied by the turn rate between consecutive samples
(`detectors.envelope.window_s`, default 3 s) is a finding when it stays above
`NyMax * g_margin` (multiplicative margin, default 1.25 — descriptor limits are optimistic
for AI) for at least three sample pairs. When the type reports no positive `NyMax`, the
detector falls back to `g_limit_default * g_margin` (default 9.0 g × 1.25). The finding's
`expected` block records `limit_source` as `airframe` or `default` and the airframe value.

The true airspeed of the in-air samples inside the same window is a finding when at least
three samples are above `max(speedMax, speedMax0, speedMax10K) * speed_margin` (default 1.25).
When the type reports none of those speeds, the detector falls back to
`detectors.envelope.max_speed_ms` (default 1100 m/s ≈ mach 3.2 at altitude, above any DCS
airframe and far below a mach-9 cheat). Set `max_speed_ms` to `0` to disable that fallback:
an airframe speed limit still applies. Ground samples never count towards the speed rule.

A sample while descending faster than `detectors.envelope.dive_descent_ms` (default 20 m/s,
up-positive, `0` disables the exemption) does not count towards `samples_over_limit`: a dive is
gravity, not airframe or engine, and DCS `speedMax` is the level-flight top speed. The exemption
does not cover a sample above `base_limit * gross_speed_factor`: that counts regardless of
vertical speed. Only the speed rule is exempt; the load factor rule is unchanged.

A speed window whose peak is above `base_limit * gross_speed_factor` (default 1.6; `base_limit`
is the airframe speed limit, or `max_speed_ms` when the type reports none) is a critical finding.
The factor is 1.6x the airframe limit: above any drag-limited dive and below a mach-9 cheat.
A lower peak is a statistical finding with the detail suffixed `(marginal)`: it is recorded and
queued like any other finding but does not raise a detector alert. Repeating it raises the
finding to critical: see Escalation below.

Both rules are recorded as findings whose detail and `measured`/`expected` fields name the speed
or load factor, the limit source, the sample count and the aircraft type, so a consistently fast
aircraft is caught even when its position jumps stay consistent with its reported speed.

### Immortal

The immortal detector looks for hits on a player aircraft that do not move its damage meter.
The mission sampler ships `unit:getLife0()` once per aircraft type alongside the descriptor
limits, and the bot computes the damage fraction of every sample as `1 - getLife() / getLife0()`.
A type whose `getLife0()` is missing or not positive is never evaluated: no damage fraction, no
immortal finding.

Every `S_EVENT_HIT` whose target unit id matches a tracked player aircraft is recorded with its
mission time, the damage fraction of the last sample before the hit and the highest damage
fraction seen during the following `detectors.immortal.settle_s` (default 3 s, sampled at 5 Hz).
The hit counts as doing nothing when that rise is below `detectors.immortal.min_damage` (default
0.01, i.e. 1 % of the aircraft's initial hit points). `detectors.immortal.min_hits` (default 1) such
hits inside `detectors.immortal.window_s` (default 120 s) raise one statistical finding; a single
landed hit that does no measurable damage is therefore enough. The counted hits are consumed by
that finding, so the repetition escalation needs a fresh set of hits for the next one. A burst of
no-damage hits is merged by the detector cooldown into one finding; lower `min_damage` further if
a gun round can legitimately settle below 1 % on your aircraft.

Hits are ignored when the target is not a tracked player aircraft (ground vehicles included), when
the shooter is the same player (own-weapon hits), when the aircraft is not in the air, or when
`life0` is unknown. Gun hits count like missile hits: the hit payload does not carry a warhead
size or damage value, so per-hit damage cannot be normalised by weapon. The hit record is cleared
when the aircraft changes (unit id change) or dies (`S_EVENT_DEAD` and the other lifecycle
events), and the mission-wide `immortal` option and the per-unit immortal list exempt the
affected aircraft.

### Allowed weapons

Every aircraft type in DCS declares which weapons its pylons accept. The detector checks the
weapon typeNames in each ammo snapshot and in every `S_EVENT_SHOT` against the allowlist of the
aircraft type the player is flying (`acSamples` frame type). A weapon whose typeName the
aircraft's own data does not contain — and that the server owner has not exempted — raises one
statistical finding. It is statistical, never alerts on its own, and escalates on repetition
like the other statistical detectors (see Escalation); a finding for the same
`(player, aircraft, weapon)` tuple is reported only once per connection session, and the
memory resets when the player's aircraft type changes.

Conservative rules, so a data gap is never a false accusation:

- An aircraft type not present in the data file is never evaluated, and an aircraft entry with
  an empty allowlist is treated as unknown rather than allowing nothing.
- An empty weapon name, or a weapon typeName that appears in no aircraft's allowlist at all, is
  treated as unknown and never produces a finding.
- A weapon entry with a zero count is ignored, and a snapshot check only runs on an aircraft
  whose allowlist is loaded.

Two maps are built separately and merged per server. The general map is generated from the
installed DCS World files only: the generator executes the DCS Lua modules in a sandboxed Lua
5.1 runtime (`lupa`), captures `declare_weapon` / `declare_loadout` calls in
`CoreMods/aircraft/AircraftWeaponPack` and the per-module weapon files to map each station
CLSID to a weapon typeName, and reads every `add_aircraft` station table (`pylon`/`Pylons`) for
the aircraft type names. The Lua sandbox carries stubs for the declaration-time helpers the
DCS weapon files call: `copyTable` / `createTableCopy` deep-copy tables, so files that build a
twin loadout from a base one (`copyTable(RIGHT, LEFT)` then `RIGHT.Elements[1].ShapeName = ...`)
evaluate instead of failing on a missing table field, and unknown globals and helper functions
fall back to a permissive callable table. The `pylon` stub returns a station table with a
`Launchers` list, so modules that assemble their station tables in code (helpers appending
`pylon_loadout` entries) are captured too. Each aircraft type also takes every
`payloads[].pylons[].CLSID` from its module's `UnitPayloads/<Type>.lua` rearm-menu preset file,
resolved through the same loadout map; the allowed set is the union of the station CLSIDs and
the preset CLSIDs. The general map additionally scans the stock MissionEditor payload presets
under `<dcs>/MissionEditor/data/scripts/UnitPayloads/*.lua` (present on every DCS install,
including the dedicated server): each file yields its `unitType` and its
`payloads[].pylons[].CLSID` list; a type the module roots already resolved (non-empty) keeps
its module set and also joins the stock preset's CLSIDs (the preset is shipped for the same
aircraft by the same installation, so a store it lists is allowed on the module type too),
and the stock preset fills an empty type or adds a type with no module Lua at all
(the Flaming Cliffs aircraft Su-27, Su-33, F-15C, MiG-29S have no module Lua on a server
install). A preset-only type whose resolved weapon set is largely contained in one
module-derived type's set (at least 80 % of its resolved weapons already allowed there, subset
included) is a MissionEditor display-name alias of that type and is dropped instead of written
as a second key. A preset-only type whose name extends a module-derived type by a short variant
suffix (Su-25T, Su-25TM over Su-25) inherits that base type's module station weapons: DCS shares
an airframe's station table across its flyable variants, so a weapon the base module declares
(`weapons.nurs.S-25-O` from the Su-25 `{S_25_O}` station) is allowed on the variant even when no
variant preset lists it; the variant is kept as its own type, never dropped as a display-name
alias. The Flaming Cliffs flyable types whose presets are their only allowlist source
(Su-27, Su-33, Su-25T, F-15C, MiG-29A/G/S, Mi-8MT, UH-1H) are kept even when another module
type shares their weapons, because their `unitType` is the player-reported internal typeName.
The general map also reads the MissionGenerator's shared `pylons` table from
`<dcs>/MissionEditor/data/MissionGenerator/GeneratorData/*.lua` (each file assigning a global
`pylons` table; it maps an aircraft typeName to `{pylonNumber = CLSID}`, DCS's standard
loadout per aircraft). Those CLSIDs are unioned into the aircraft's allowed set (resolved like
any other CLSID, so unresolved ones are requested from the runtime API); this covers ClSIDs no
rearm preset lists, e.g. the UH-1H `M261_MK151` launcher (M151 rockets) and the MiG-29S R-27ET.
The general map also unions the DCS unit database's per-aircraft station table read at runtime
from the hook's `db` global: every `db.Units.*.*[..]` entry whose `type` is a string and whose
`Pylons` is a table contributes each `Pylons[].Launchers[].CLSID` to that aircraft type. This
is the engine's own allowlist — the stock presets are rearm menus only and can omit a station a
player can still load (e.g. the Su-33 unit database lists the `{S_25_O}` and `{TWIN_S25_O}`
stations, so `weapons.nurs.S-25-O` is allowed on the Su-33 even though no Su-33 preset carries
it). The station CLSIDs resolve through the same loadout and runtime maps as any other
reference (unresolved ones are requested from the runtime API).
`declare_weapon` tables whose wsType name code is the engine placeholder (`WSTYPE_PLACEHOLDER`,
not numeric) are bound to a legacy wsTypes identifier code when no weapon declared that numeric
code, exactly one placeholder weapon name extends the identifier, and either the weapon name
equals the identifier or its `display_name_short` equals the identifier and DCS's weapon
encyclopedia (`MissionEditor/data/scripts/Enc/Weapon/<typeName>.txt`) names the weapon by that
name. A rack loadout borrowing the legacy code then resolves to the live weapon's typeName
instead of the wsTypes identifier (`FAB_250` -> `weapons.bombs.FAB-250-M62`, `AO_2_5RT` ->
`weapons.bombs.AO-2.5RT`), while ambiguous families such as the Mk-82/Mk-83 variants and
identifiers DCS names directly are left alone.
Lua modules are
executed from `CoreMods/aircraft` and the install's `Mods/aircraft`; every aircraft type that
resolves to at least one weapon is written (there is no flyable filter — a dedicated server
installation does not carry the stock flyable module entries). An aircraft whose resolved
allowed set is empty is dropped from the written matrix entirely (it stays unknown to the
detector instead of flagging every weapon).

The generator report carries a coverage sweep over every declared `(aircraft, CLSID)`
reference from all its sources (module station tables and module presets, stock presets,
MissionGenerator `pylons`, the runtime station table): `report["coverage"]` holds
`declared_references`, `resolved_references`, `dropped_aircraft_references`, `gap_count` with
`gap_examples` (a reference that resolves to a weapon typeName but is missing from the
aircraft's allowed set, or whose aircraft is absent from the matrix without being a deliberate
drop) and `unknown_count` with `unknown_examples` (a reference whose CLSID resolves to no
typeName and that DCS did not report as a known non-weapon). `scripts/sweep_allowlist.py
--dcs-path <install> [--stations <cache>] [--runtime <cache>]` runs the sweep read-only,
prints the counts and examples and exits non-zero on any gap; `scripts/build_allowlist.py`
prints the same summary lines when it writes the shipped file.
The general map is cached at
`<bot root>/.cache/anticheat/general/<install hash>/allowed_weapons.json`, shared by every
instance on the node; `<install hash>` is the first 16 hex digits of the SHA-256 of the
installation path, so two installations never collide. The mod map is generated
from one instance's `Saved Games/<instance>/Mods/aircraft` only, with the DCS installation's
weapon pack and `wsTypes` database still resolving CLSIDs, and is cached at
`<bot root>/.cache/anticheat/mods/<instance>/allowed_weapons.json`. An instance without that
directory or with no Lua files in it caches an empty map. A Lua module that does not evaluate
is skipped and listed in the report; a module that evaluates without declaring an aircraft is
not a skip, and an `add_aircraft` mention inside a Lua comment does not make a file an aircraft
declaration (the C-130J declaration file keeps its `-- add_aircraft(C130J_30)` commented and is
registered by its `entry.lua`). Unresolved station and preset CLSIDs are not written.
A generation with unresolved CLSID references logs one WARNING naming the count, the top files
by unresolved count and the skipped files; CLSIDs DCS's runtime API explicitly reported without
a wsType are treated as known non-weapons: they stay in the raw unresolved list and cache but
are excluded from the warning count and top-file math, and the line names how many non-weapon
references were ignored (when only known non-weapons remain, an INFO line is logged instead).
The report carries the unresolved count per aircraft and the unresolved CLSID list per aircraft.
Deprecated CLSID aliases are followed: a loaded
module file's `local Name = "value"` string constants referenced from `["{old}"] = Name` table
entries give old -> new CLSID edges, followed transitively and cycle-safely, so a loadout
declared under the modern CLSID also resolves a legacy station reference.

Unresolved CLSIDs are not guessed: the generator report carries the full unique list
(`unresolved`) and each cache file stores it next to its fingerprint. After a mission's
allowlist resolve the bot asks DCS for those CLSIDs through the anticheat hook command
environment: `acResolveClsids` receives batches of up to 250 unique CLSIDs (at most 4000 per
mission), calls `get_weapon_and_count_from_launcher(clsid)` once per CLSID per mission
(pcall-guarded) and sends the numeric wsType tuple back with `acClsidWeapons`. Each batch
request carries a `batch_id` that the answer echoes; all batches of one resolution round are
collected until every batch answered or the round timeout passed, then their maps are merged
once and the general map is regenerated at most once for that round (a round that adds no new
mapping and no new non-weapon entry triggers no regeneration and no new request). The bot maps
the tuple's category prefix and name code through the same `Scripts/Database/wsTypes.lua`
section map the generator uses (`{4,5,36,36}` -> `weapons.bombs.GBU_10`, `{4,4,7,19}` ->
`weapons.missiles.P_77`) and persists the CLSID -> typeName map at
`<bot root>/.cache/anticheat/dcs_clsid_weapons.json`, keyed by the general installation
fingerprint so a DCS update asks DCS again. CLSIDs a round answered without a usable wsType are
persisted at `<bot root>/.cache/anticheat/dcs_clsid_nonweapons.json` (same fingerprint key):
they are not requested again for that fingerprint, are reported in the cache/report as known
non-weapons, and stay in each cache's `unresolved` list. A regenerated generation applies the
runtime map as an extra resolve step before the empty guard; when the runtime map or the
non-weapon set changes for cached unresolved CLSIDs the general and mod caches are regenerated,
and every source log line and the generator report carries the `runtime resolved <R> CLSIDs`
and `known non-weapons` counts.

The DCS unit-database station table travels the same hook: when no station map is cached for
the installation's general fingerprint the bot sends `acReadStations` (one command per round,
never while a round is pending); the hook reads `db.Units.*.*[..]` once per DCS process and
answers with `acAircraftStations` chunks (`aircraft` = `{typeName: [CLSID, ...]}`,
`chunk_index`/`chunk_count`/`total_aircraft`; at most 600 CLSIDs per chunk, so a message fits
one bot payload). The bot reassembles the chunks, stores the map at
`<bot root>/.cache/anticheat/dcs_aircraft_stations.json` keyed by the general installation
fingerprint (one map per fingerprint, replaced atomically, written only when the map changed)
and schedules one regeneration when it changed. A hook with no unit database answers one
`acAircraftStations` with `chunk_count: 0` and an `error`; the bot logs one WARNING per server
(`Anticheat runtime stations on <server>: unit database unavailable`) and stores nothing. A
round whose chunks do not all arrive within 10 s is dropped with one WARNING naming the
received chunk count. The general allowlist cache document carries a `station_map_digest`
(SHA-256 over the normalized station map); when the stored digest differs from the cached one
the general map is regenerated (`Anticheat: runtime station table for <server> (<dcs_path>)
changed; regenerating general map`). Every cache hit/regeneration line names the station
aircraft count, and the generator report carries `station_aircraft` (station-map types that
resolved at least one weapon) and `station_clsids` (station CLSID references read).

The effective matrix for a server is the general map updated with the mod map: a mod typeName
wins for its own aircraft type. Shipped entries missing from the general map fill the gaps.
At plugin load the general map is resolved for the node's DCS installation
(`nodes.<node>.locals.DCS.installation`, expanded) in one background task, without waiting for
a server: a cache hit logs one INFO line, a miss regenerates and logs the elapsed seconds. A
node config without that key logs one WARNING at startup naming `DCS.installation`. A server
registration or mission load during that startup task waits for it instead of starting a second
generation for the same installation; once it finished, the general map is a cache hit.
The bot resolves both parts once per mission load (and on registering a running server) off the
event loop from the DCS install directory (`nodes.<node>.locals.DCS.installation`); the mod map
uses the instance's Saved Games home (`instance.home`). Resolution runs as a background task:
server registration and mission loads never wait for it. Sampling starts immediately with the
matrix already available (the previous matrix, the cached files without a fingerprint pass, or
the shipped file), and the background task swaps the matrix in when it finishes. The swap
replaces only each server's allowlist in place; the detector's session memory (reported
(player, aircraft, weapon) tuples and escalation counts) is kept. While a matrix refresh is
pending (server registration, mission load, or a runtime CLSID round that added entries) the
`allowed_weapons` detector is suspended: a finding is never raised against a matrix that is
already known to be superseded, and weapons seen during that window are not remembered, so a
still-disallowed weapon is reported after the swap. A swap also stays suspended until the
runtime station table for the installation fingerprint is resolved: when no station map is
cached the bot sends `acReadStations` and keeps the detector suspended while that round is
pending (the stored map schedules a regeneration that swaps the matrix in and resumes; an
unavailable unit database, a failed send or the 10 s timeout resumes the current matrix). The
sampling-start reset preserves that suspension while a refresh or station round is pending. A
restart with a valid general cache therefore starts from the cached map, never the shipped
file, and raises no finding before the cached/generated matrix and its runtime station data are
in place. A failed refresh keeps the previous matrix and only moves the station gate the same
way. A mission load
cancels and supersedes any still-running resolve; a superseded generation never writes either
cache. Each cache file holds its map and a stat-only fingerprint of its own inputs: the roots,
every Lua source file's path, size and mtime, and for the general map the installation path,
the stock MissionEditor payload preset directory
(`MissionEditor/data/scripts/UnitPayloads`), the MissionGenerator data directory
(`MissionEditor/data/MissionGenerator/GeneratorData`), the weapon encyclopedia directory
(`MissionEditor/data/scripts/Enc/Weapon`, `.txt` entries) and
`Scripts/Database/wsTypes.lua` (file content is never read for hashing). When the general
fingerprint matches, the general cache is used and nothing is regenerated; after a DCS update or
a mod change the affected map is regenerated with `lupa` and its cache is replaced atomically.
The per-cache-path write lock serializes concurrent writes. The general fingerprint is computed
once per installation path and shared by every server in the process for its lifetime, so a DCS
update is picked up on the next bot restart or when the general cache file is deleted (a missing
cache forces a fresh walk and regeneration); the mod fingerprint is recomputed on every resolve
and is tiny. Log lines name each part (general cache hit or
regeneration per installation path, mod map hit or regeneration per instance, including zero mod
aircraft) plus the merged counts, with elapsed seconds. A general generation that returns 0
aircraft is a failure: its result is never written and never replaces the previous cache. A
general cache file whose aircraft map is empty is treated as missing, so it is regenerated on
the next resolve. A failed part keeps its previous cache (even when stale) or the shipped map
(general) / an empty map (mod), logs one warning and never blocks the bot. An empty merged
matrix logs one warning per server (`every weapon stays unknown`).

The shipped `plugins/anticheat/allowed_weapons.json` (a flat JSON object mapping aircraft
typeName to the sorted list of allowed weapon typeNames) is the fallback for the general map
when it cannot be built or read, for the whole map or for entries missing from it. It carries
87 flyable aircraft types and 1683 weapon entries; AI-only types are excluded, while the
generated per-install map covers every aircraft type with DCS payload data.
Set `detectors.allowed_weapons.data_file` to a JSON path to run a
server against that fixed local allowlist instead (the mod map is not merged into a configured
data file).

### How to verify

The matrix is resolved when a server registers as running and on every mission load, and each
resolve logs one line per part plus the merged result:

| Source | Log line |
|---|---|
| startup, no DCS installation path | `Anticheat: node config has no DCS.installation path; general allowed-weapons map not built at startup` (WARNING, once at plugin load) |
| startup general map | the general cache hit / general regenerated lines below, with the node name as `<server>` |
| configured data file | `Anticheat: allowed-weapons data file for <server>: <N> aircraft, <M> weapons (<path>)` (INFO) |
| general cache hit | `Anticheat: allowed-weapons general cache hit for <server> (<dcs_path>) (fingerprint <T> s): <N> aircraft, <W> weapons, runtime resolved <R> CLSIDs` (INFO) |
| general regenerated | `Anticheat: allowed-weapons general regenerated for <server> (<dcs_path>) in <T> s: <N> aircraft, <W> weapons, runtime resolved <R> CLSIDs` (INFO) |
| mod map cache hit | `Anticheat: allowed-weapons mod map cache hit for <server> (<instance_home>) (fingerprint <T> s): <N> mod aircraft, runtime resolved <R> CLSIDs` (INFO) |
| mod map regenerated | `Anticheat: allowed-weapons mod map regenerated for <server> (<instance_home>) in <T> s: <N> mod aircraft, runtime resolved <R> CLSIDs` (INFO, plus ` (no Mods/aircraft files)` when empty) |
| merged matrix | `Anticheat: allowed-weapons merged for <server> in <T> s: <N> aircraft (<M> mod), <W> weapons, runtime resolved <R> CLSIDs` (INFO) |
| runtime map gained entries | `Anticheat: runtime CLSID map gained <K> entries for <server> (<dcs_path>); regenerating general map` (INFO) |
| runtime CLSIDs mapped | `Anticheat runtime CLSIDs on <server>: <M> CLSIDs mapped to a typeName, <K> new (fingerprint <hex>)` (INFO) |
| runtime stations stored | `Anticheat runtime stations on <server>: <N> aircraft (<K> changed), <C> station CLSIDs (fingerprint <hex>)` (INFO) |
| runtime stations unavailable | `Anticheat runtime stations on <server>: unit database unavailable` (WARNING, once per server, then DEBUG) |
| runtime stations timed out | `Anticheat runtime stations on <server>: timed out with <R> of <C> chunk(s) received` (WARNING) |
| runtime station table changed | `Anticheat: runtime station table for <server> (<dcs_path>) changed; regenerating general map` (INFO) |
| empty merged matrix | `Anticheat: allowed-weapons matrix for <server> is empty; every weapon stays unknown` (WARNING, once per server, then INFO) |
| empty general cache | `Anticheat: general allowed-weapons cache <path> is empty; regenerating` (WARNING) |
| shipped fills gaps | `Anticheat: shipped matrix filled <N> aircraft missing from the general map for <server>` (INFO) |
| initial load, general cache present | `Anticheat: allowed-weapons general cached matrix for <server> (<dcs_path>): <N> aircraft, <W> weapons, runtime resolved <R> CLSIDs` (INFO) |
| initial load, general cache missing | `Anticheat: allowed-weapons general cache missing for <server> (<dcs_path>); using shipped matrix: <N> aircraft` (INFO) |
| initial load, mod cache present | `Anticheat: allowed-weapons mod map cached matrix for <server> (<instance_home>): <N> mod aircraft, runtime resolved <R> CLSIDs` (INFO) |
| initial load, mod cache missing | `Anticheat: allowed-weapons mod map cache missing for <server> (<instance_home>); using 0 mod aircraft` (INFO) |
| no DCS install path | `Anticheat: node configures no DCS installation path for <server>; using shipped matrix: <N> aircraft` (WARNING, once per server, then INFO) |
| no instance home | `Anticheat: instance home unavailable for <server>; using shipped matrix: <N> aircraft` (WARNING, once per server, then INFO) |
| background resolve failure | `Anticheat: allowed-weapons refresh failed on <server>: <error>` (WARNING, once per server, then DEBUG; previous matrix kept) |

A generation failure logs its warning plus `Anticheat: using shipped matrix for <server>: <N>
aircraft` (INFO, general) or `Anticheat: using empty mod map for <server>` (INFO, mod) when no
previous cache exists, or `Anticheat: using previous general allowed-weapons cache for <server>
(<dcs_path>)` / `Anticheat: using previous mod allowed-weapons cache for <server>
(<instance_home>)` (WARNING) when one does.

The cache files are `<bot root>/.cache/anticheat/general/<install hash>/allowed_weapons.json`
for the general map, `<bot root>/.cache/anticheat/mods/<instance>/allowed_weapons.json` for
the mod map, `<bot root>/.cache/anticheat/dcs_clsid_weapons.json` for the runtime
CLSID -> typeName map and `<bot root>/.cache/anticheat/dcs_aircraft_stations.json` for the
runtime unit-database station map (both keyed by the general installation fingerprint). Each
allowlist cache holds its aircraft map, its source fingerprint, the unique `unresolved` CLSID
list, the `runtime_clsids` it applied and the `station_map_digest` it was built with.
`<bot root>` is the repository
root derived from the plugin file path, like the radar cache under `.cache/radar`. Delete a file
to force its regeneration on the next mission load.

The generator is also a CLI for the same function:

```
./venv/bin/python plugins/anticheat/scripts/build_allowlist.py \
    --dcs-path "/path/to/DCS World Server" \
    [--mods-root "/path/to/Saved Games/<instance>/Mods/aircraft"]
```

It prints the aircraft count, per-aircraft weapon count, total resolved weapons, the dropped
empty aircraft, the unresolved count per aircraft, the unresolved CLSIDs of the Flaming Cliffs
types (Su-27, Su-33, F-15C, MiG-29S, J-11A), the runtime station counts, the coverage sweep
counts and examples and the skipped modules, and writes
`plugins/anticheat/allowed_weapons.json` by default (`--output` overrides the target). A result
with 0 aircraft exits non-zero and does not write the output. The read-only sweep check is
`plugins/anticheat/scripts/sweep_allowlist.py --dcs-path <install> [--stations <cache>]
[--runtime <cache>]`; it exits non-zero when a resolved DCS-declared pair is missing from the
generated matrix.

Exemptions are the server owner's decision and are granted per aircraft type.
`detectors.allowed_weapons.exemptions` maps an aircraft typeName (the same typeName the
detector matches, e.g. `F-16C_50`, `FA-18C_hornet`, `Su-27`, `Su-33` or a mod type name) to a
list of weapon typeName patterns. Each pattern is matched case-sensitively against the full
weapon typeName with shell globbing (`fnmatchcase`): a plain typeName is an exact match, and
`*` (any run), `?` (one character) and `[seq]` (character set) are patterns. An aircraft type
that is not listed gets no exemption; there is no global wildcard key. In this example the
Su-27 and Su-33 may carry the PL-12 while an F/A-18C carrying a PL-12 is still flagged:

```
detectors:
  allowed_weapons:
    exemptions:
      Su-27:
        - weapons.missiles.PL_12      # exact typeName, exempted on the Su-27 only
      Su-33:
        - weapons.missiles.R_27ER*    # pattern: R_27ER, R_27ER_ET, ...
```

A config that still holds the retired flat list form (`exemptions: [weapons.missiles...]`)
logs one warning per server explaining the per-aircraft shape and applies no exemption from
it.

### Escalation

Every statistical finding is counted per `(player, detector)` within the player's connection
session. The third statistical finding of the same detector for the same player — and every
one after it — is raised as critical instead, its detail prefixed `repeated 3x in this session:
`. The count clears on a player disconnect or reconnect and on mission load; it survives a
respawn, because the lifecycle track reset is not a new connection session. Critical findings
are never counted or demoted.

### Fuel rise

Fuel in the air may not rise above the baseline seen since the last re-baseline unless a tanker
contact or a new aircraft explains it; grounded samples and tanker contact re-baseline too. A
rise larger than `detectors.fuel.gauge_floor` (default 0.01 of capacity, 1 %; DCS fuel readings
quantise in steps of about 0.1 %, so smaller rises are gauge noise and never flag) that persists
for `detectors.fuel.give_up_s` (default 8 s) is a critical finding; a shorter one is treated as a
gauge or script glitch. The baseline is the lowest credible level since the last re-baseline, so
a slow drip is caught like a step and successive small increments accumulate: the baseline does
not follow the level upward, so a steady climb of many 0.1 % steps still crosses the 1 % floor.
A reading at or below the 5 % glide floor (`flatline_floor`,
a built-in constant) is empty or not yet initialised — a spawn or air start before the loadout
applies — and is never a baseline: the detector waits for the first credible level, and an empty
reading later in the flight never lowers an existing baseline. An empty reading also starts a
2 s settle (built-in constant) in which credible levels re-baseline freely with no rise armed,
so a spawn, air start or bot restart that reports 0 and then a partial level before the true
level cannot anchor a finding. A DCS `S_EVENT_REFUELING` (or `S_EVENT_REFUELING_COMPLETE`) for
the player re-baselines the fuel level with the same 2 s settle window, so a refuel the engine
reports — including one fired on an aircraft after its pilot died — never becomes a finding, while
rows of the frame batch sampled before the event cannot anchor the old level. The baseline is
also reset whenever the player's aircraft changes: a unit id change, an aircraft type change, a
death or birth lifecycle event, entering an aircraft (`S_EVENT_PLAYER_ENTER_AIRCRAFT`), a slot
change (`onPlayerChangeSlot`) and a player stop.

### Fuel flatline

A fuel reading that does not change by more than `1e-6` over
`detectors.fuel_flatline.window_s` (default 60 s) while the aircraft is airborne is a statistical
finding. There is no airspeed gate: a helicopter at 30 m/s or in a hover is evaluated like a
fixed-wing aircraft. The last sample must be airborne and at least 15 s of the window must be
airborne samples (a shorter configured window requires its whole span), so a parked, taxiing or
shut-down aircraft never flags. The aircraft must also move: the summed airborne path over the
window must reach 50 m (the built-in motion floor). A unit frozen in place — a ghost the server
still lists after its client dropped, which can jitter a metre or two — is therefore never a
flatline even with constant fuel, while a flying fixed-wing aircraft or helicopter clears the
floor easily and a hovering helicopter burns fuel, so it never holds the constant-fuel window
anyway. A finding records the measured path in `measured.path_m`. A landing does not break the
evidence when the fuel stays
identical through the ground stop: a ground refuel that changes the level breaks the constant-fuel
window, while an unchanged level carries across the stop. A reading at or below the glide floor
of `0.05` (5 % of a full tank) is legal and never a finding: an empty tank has nothing to burn,
and a jet with flamed-out engines gliding on residual fuel keeps its last reading. The floor is a
built-in constant, not a config key.

The same detector carries a long-window no-burn rule that catches fuel kept constant by
sub-floor top-ups (a sawtooth that drops and is topped back up by less than the 1 %
`fuel.gauge_floor`, so it never rises above the baseline and is never exactly constant). Over a
built-in window of 300 s (`fuel_burn_window_s`) the largest decrease from the running peak of
the fuel level must reach a built-in floor of 0.5 % of capacity (`fuel_burn_floor`); below that
it is a statistical `fuel_flatline` finding with the detail `fuel did not decrease over 300 s in
the air`. It still holds when the fuel holds no upward step at all, but the 60 s flatline
normally reports that first. Every sample in the window must be airborne and free of tanker
contact, the level must stay above the 5 % glide floor throughout, the aircraft must move at
least 50 m over the window (a frozen ghost burns nothing), and the window must not overlap an
engine-out span or a refuelling event. A window needs the full 300 s of history, so a track just
created by a spawn, a reset or a restart, and any aircraft that was grounded inside the window,
is never flagged until a full airborne window has passed. The detector name stays
`fuel_flatline` so review, exemptions and the console page need no new entry.

Engine state comes from the `S_EVENT_ENGINE_SHUTDOWN` and `S_EVENT_ENGINE_STARTUP` mission events,
tracked per server and per unit id (`initiator.unit.id_`). A shutdown marks that aircraft engine-out
and a startup closes the span again; a second shutdown of an already engine-out unit is folded into
the open span, and any startup of that unit clears the out state (multi-engine simplification: one
shutdown marks the whole aircraft out, one relight ends it). While a unit is engine-out every
`fuel_flatline` window is skipped, and after a relight a window whose span overlaps the engine-out
span is skipped too, so a fresh full window is required before the detector evaluates that aircraft
again. The engine-out state is cleared when the unit dies or leaves the unit (`S_EVENT_DEAD`,
`S_EVENT_PILOT_DEAD`, `S_EVENT_PLAYER_LEAVE_UNIT`, `S_EVENT_PLAYER_ENTER_AIRCRAFT`), when the
unit id changes (respawn, slot change, `S_EVENT_BIRTH`) and on mission load; a `fuel_flatline`
finding records `measured.engine_out` as `false`. A track is reset on the lifecycle events, on
`onPlayerChangeSlot`, on a unit id or aircraft type change, and when the life meter rises (a dead
airframe alive again). The `fuel` rise detector is not affected by engine-out: a rise in the air
is still evidence.

### Displacement

Displacement is an airborne term only: both the current sample and the previous one must be
`in_air` before positions are compared. A jump is only compared between two samples of the
same flight: the same unit id, the same
aircraft type, a living airframe and a gap no longer than `detectors.displacement.max_gap_s`
(default 5 s). A longer gap, a type change or a restored life (a dead airframe alive again)
resets the track and the frame starts a fresh baseline, so a respawn, a new aircraft or a
sampling gap never becomes a displacement finding. A lifecycle event for a player
(`S_EVENT_BIRTH`, `S_EVENT_DEAD`, `S_EVENT_PILOT_DEAD`, entering or leaving a unit or aircraft), a
slot change (`onPlayerChangeSlot`), a connect or a disconnect resets that player's track as well.

### Hit without shot

A non-gun hit is a finding only when the shooter has no `S_EVENT_SHOT` event at all in the
session. Every shot of a shooter is recorded for the whole session with no timer: any shot — of
any weapon name, with any weapon object id, and however long before the impact (a Phoenix launch
can be minutes older than its impact) — clears every later hit of that shooter. There is no
correlation window and no weapon-name matching. A gun hit is excluded from this rule and checked
by range instead.

A `hit_without_shot` finding carries the triggering `S_EVENT_HIT` payload as `measured.hit_event`.
A finding is only raised when the shooter has no shot event, so `measured.last_shot` is `None`
and the recorded-shot evidence lists (`measured.shots_in_window` and
`measured.shot_weapon_ids`) are empty. `measured.hit_event` is a plain JSON-safe copy of the
event data.

`detectors.hit_without_shot.restart_grace_s` (default 180) is a grace period after the ledger is
created or reset. Inside it, a non-gun hit with no recorded shot is not reported: a bot
restarted mid-sortie starts with an empty ledger, so launches that happened before the restart
are missing. The grace is independent of the shot record. A gun hit is never gated by the grace;
it is still checked by range.

### Unlimited weapons

The ammo loadout is sampled every `ammo_sample_seconds`. A snapshot on the ground is a fresh
baseline and clears the shot counters; the first snapshot in the air after a ground sample is
the takeoff baseline, so a rearm finished just before wheels-up is never reported as a rise.
After that the airborne baseline stays fixed: a weapon count above it is a finding, and more
`S_EVENT_SHOT` events of a weapon than the baseline carried is a finding. Every finding carries
the baseline snapshot in `measured.baseline_entries`, a sorted list of `{weapon, count}`.

Each player unit is sampled once per tick: a unit returned by more than one coalition side
query (or listed twice in one) is deduplicated by its unit id, and the ammo block of one
message carries at most one entry per unit id. The host DEBUG log prints an `acSamples` message
as a compact summary (`acSamples t=… rows=… ammo=… ammo_entries=…`) instead of the full JSON;
the sampling cadence is unchanged.

The shot and rise counts are family-aware: a shot reported under a base name borrows every
baseline entry whose normalised name extends that base name (`weapons.missiles.AGM_114` counts
both `AGM_114` and `AGM_114K` together, because DCS reports variant launches under the base
name). A shot reported under a more specific name never borrows a shorter baseline entry, so an
`AIM_9X` shot against a carried `AIM_9` is still a finding. Airborne ammo rises are compared on
the same family total. Every finding lists the entries it used in `measured.carried_by_weapon`,
a `{weapon, count}` mapping.

Ground units are exempt: a player in a Combined Arms vehicle (a unit whose DCS
`Group.Category` is not `AIRPLANE` or `HELICOPTER` — ground, ship, train) has no reliable ammo
model (rearming ground units nearby is legitimate and not sampled), so its baseline is dropped
and neither its ammo snapshots nor its `S_EVENT_SHOT` events are checked. The sampler ships the
unit category with every ammo snapshot; a shot event carries it in `initiator.category`. An
aircraft or helicopter flown by the same player stays checked.

`detectors.unlimited_weapons.warmup_s` (default 10) is a grace period after an air start (a
player whose first snapshot is taken in the air). While it runs, growth is adopted into the
baseline: the baseline rises to the highest count seen and a drop never lowers it, and no rise
or shot finding is reported. An AH-64D still populating its loadout (8 AGM-114 before both
M299 racks register 16) is therefore not flagged. Shots fired during the warmup are counted and
checked once the adopted baseline is known, on the first snapshot or shot after the warmup
ends. A ground or takeoff baseline has no warmup. Setting `warmup_s` to `0` disables it.

### Mission exemptions

The mission sampler reads `env.mission` once per sampling start and ships an `acExemptions`
payload carrying the mission-wide flags from `forcedOptions` (`immortal`, `fuel` as
`unlimited_fuel`, `weapons` as `unlimited_weapons`) and `immortal_units`, the names of every
group and unit whose task or route chain carries a `SetImmortal` action with `value = true`.
Trigger actions stored as Mission Editor Lua strings are not parsed; anything that cannot be read
is skipped silently. The listener resets the stored exemptions on every mission load.

Mission-wide `unlimited_fuel` suppresses `fuel` and `fuel_flatline` findings for the mission;
mission-wide `unlimited_weapons` suppresses `unlimited_weapons` findings; mission-wide
`immortal` and the per-unit `immortal_units` list exempt the aircraft from the immortal detector.
One INFO notice per mission and option records that the exemption is active. Mission exemptions
are always respected; there is no config switch to disable them.

### Injected spawns

DCS raises `S_EVENT_BIRTH` for every unit that appears, and a unit the mission created always
arrives with an `initiator` the script can name. A birth payload with **no `initiator` key at all**
is therefore an object injected from outside the mission — the aircraft does not exist in the
mission file, has no group and no pilot. A burst of them (`detectors.injected_spawn.min_events`
inside `detectors.injected_spawn.window_s`) is recorded as one `ac_incidents` row and raised to
the admins as one alert; `detectors.injected_spawn.cooldown_s` keeps a 240-unit burst from
becoming 240 alerts.

A birth is mission-owned when its object id has low byte 1 (`id & 0xFF == 1`, owner 1) and is
never counted; this covers units spawned at mission start and late-activated mission groups.
The object id is read from `initiator.unit.id_` (the unit's internal id, also sent explicitly as
a numeric `initiator.object_id` by missionstats' Lua), falling back to `object_id`. The string
`initiator.id` is the Mission Editor unit id and is never used for the owner check.

The same owner check runs on every `S_EVENT_SHOT`, `S_EVENT_HIT` and `S_EVENT_KILL`: the
`weapon.id` of the event payload is the weapon object's internal id (`event.weapon.id_`, a
number forwarded by missionstats' Lua when DCS provides the weapon object). Its low byte is the
owner index: `1` for AI, or the player's mission id for a weapon a player's aircraft owns. The
initiator's owner byte is the low byte of its internal object id (`initiator.unit.id_`, fallback
`initiator.object_id`), and DCS net player ids are unique per connection (`1` is the server).

The expected owner is the player sitting in the firing unit. The listener resolves that player
among the active players by the initiator's player name (`initiator.name` / `initiator.player`,
falling back to `initiator.unit.player`) or by the unit's object id (`player.unit_id`), and
resolves the player whose DCS net id equals the weapon's owner byte. The weapon's owner byte
must equal that seated player's net id; without a seated player it must equal the initiator's
own owner byte (`1` for AI on both sides). A player sitting in a server-spawned (AI-owned) unit
therefore owns the weapons the unit fires: weapon owner byte `2`, initiator owner byte `1`, and
active player id `2` in the unit is a match, never a finding, and the event is attributed to
that player.

A weapon whose owner byte does not match is a mismatch. When it belongs to a resolved active
player (the weapon's owner, else the seated player), the event is attributed to that player:
the finding is recorded against their session — an `ac_evidence` row and an `ac_flags` row
with the weapon name, id and both owner bytes in `measured` — and alerts like any other
player finding. Only when no player can be resolved (for example an AI unit firing a weapon
whose owner byte names no active player) is it recorded as one server-scoped `ac_incidents`
row and raised as one alert carrying the weapon name and id, the weapon owner byte, the
initiator's object id and owner byte, and the firing unit (candidate only, not proof). A
weapon id is checked once, so the hit or kill that follows its shot does not repeat it.

The weapon rule is not burst-tolerant: unlike a lone unattributed birth, one such weapon is
already a contradiction. `detectors.injected_spawn.cooldown_s` is the server-level cooldown
between two server-scoped weapon incidents, and the weapon watch's own cooldown spaces repeated
checks. A payload without a usable integer weapon id or initiator object id never produces a
finding; an `S_EVENT_KILL` whose weapon object is absent from the event carries only the weapon
name and is skipped. `S_EVENT_KILL` carries `initiator.object_id` and, when DCS provides
`event.weapon`, `weapon.id` through the same missionstats forwarding as the other events.

**An unattributed birth opens no flag; a weapon mismatch with a resolved player is a player
finding.** The birth evidence is that units appeared, not who made them appear; its alert
carries the accounts that were connected and in no aircraft (`slot == -1`) at that instant: a
spectator leaves no slot-log footprint, so this is the only handle the logs give. A weapon
mismatch recorded as an `ac_incidents` row pairs the firing unit in its payload as a candidate;
treat both as a starting point for a human, never as proof. A mismatch attributed to a resolved
player is stored and alerts like every other finding, and never sanctions the player.

## Install

1. Copy `plugins/anticheat/` into the bot's `plugins/` directory.
2. Add `anticheat` to `opt_plugins` in `config/main.yaml`.
3. Create `config/plugins/anticheat.yaml` (generated from `schemas/anticheat_schema.yaml` by the
   config tool, or written by hand — see the sample below).
4. Restart the bot. The database tables are created on first load; no manual SQL is needed.

The mission side needs `mission` in the DCS setting `allow_dostring_in` (the same prerequisite
the MissionStats plugin already relies on). `lua/commands.lua` and `lua/callbacks.lua` are
installed into the DCS installation automatically on plugin load.

Once per mission start the anticheat hook command handler (`lua/commands.lua`, the same DCS hook
environment the mission plugin's `getWarehouseResources` runs in) runs a diagnostic probe. It
logs the global table keys, the `get_all_available_resource_for_warehouse()` weapon summary, the
two CLSID weapon lookups and the availability of weapon/launcher/loadout functions to the DCS
log at INFO, and ships the full weapons list (wsType → wsTypeStr) to the bot, which writes it to
`<bot root>/.cache/anticheat/dcs_weapons.json` and logs the counts. The probe is read-only and
pcall-guarded; a failure is logged once and sampling continues.

## Configuration

Anticheat is configured in `config/plugins/anticheat.yaml`; a sample is shipped as
`samples/plugins/anticheat.yaml`, and the block below shows it with the same per-key
comments.

```yaml
DEFAULT:
  enabled: true                  # Collect behavioural evidence on this server. No finding ever sanctions a player.
  samples_per_second: 5          # Sampling rate for player aircraft. Five is the calibrated default; two is the low-cost fallback.
  flush_seconds: 1               # How many seconds of samples are shipped to the bot in one message.
  ammo_sample_seconds: 2.0       # How often each player's ammo loadout is sampled for the unlimited-weapons detector.
  retention_days: 30             # How many days stored screenshots, Tacview clips and closed sessions are kept; a daily cleanup deletes older rows and their node files. Confirmed evidence is moved to Screenshots/evidences and kept permanently. 0 keeps them forever.
  # channel: 1122334455667788    # Discord channel id for anti-cheat alerts and takeoff screenshots; absent = the server's admin channel.
  probe:                         # temporary diagnostic
    ammo: false                  # Ship each player's ammo list with acSamples when it changed and log it at INFO.
    shots: false                 # Log the raw S_EVENT_SHOT payload at INFO.
    timing: false                # Log tick and flush durations at INFO at most once per minute.
  alerts:                        # Admin alert delivery for critical findings. Evidence and review flags are written either way.
    enabled: true                # Send admin alerts for critical findings; false keeps recording evidence and flags without alerting.
    cooldown_s: 300              # Minimum seconds between two alerts for the same player and detector.
    mention: true                # Post the alert without pinging admins when false; the message is still sent.
  screenshots:                   # Screenshots of players, captured once per connection session.
    # channel: 1122334455667788  # Discord channel id for takeoff screenshot alerts only; absent = the top-level channel, then the server's admin channel. Detector screenshot alerts stay on the top-level channel.
    takeoff: evidence            # What happens on a player's first takeoff in a connection session: none disables the capture; evidence stores the screenshot on the server node with an ac_screenshots row; alert sends it with the alert; both does both. One of none/evidence/alert/both.
  detectors:                     # Per-detector blocks. Omit a key to keep the built-in default.
    fuel:                        # Fuel rising in the air without a legal cause.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: true                # Send the admin alert for a critical finding of this detector.
      screenshot: evidence       # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      gauge_floor: 0.01          # Rise above the gauge-noise floor (1 % of capacity), as a fraction of capacity, that counts as a finding; the baseline stays the minimum.
      give_up_s: 8.0             # Seconds a rise has to persist before it is evidence; a shorter one is treated as a gauge or script glitch.
    fuel_flatline:               # Fuel that never moves while the aircraft is flying.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: false               # Send the admin alert for a finding of this detector; it is statistical, so it never alerts.
      screenshot: evidence       # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      window_s: 60               # Seconds of constant fuel while flying that counts as a statistical finding.
    envelope:                    # Turn rate implying a load factor above the DCS airframe NyMax limit, or true airspeed above the DCS speedMax limit.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: true                # Send the admin alert for a critical finding of this detector.
      screenshot: evidence       # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      g_limit_default: 9.0       # Fallback load factor limit in g when the DCS descriptor reports no NyMax for the aircraft type.
      g_margin: 1.25             # Multiplier applied to the airframe limit before a turn rate counts as a finding.
      window_s: 3.0              # Window over which an over-limit load factor has to hold to count as sustained.
      max_speed_ms: 1100.0       # Fallback true airspeed limit in m/s when the airframe reports no speedMax; sustained readings above it are a finding. 0 disables this fallback, an airframe limit still applies.
      speed_margin: 1.25         # Multiplier applied to the DCS airframe speedMax limit before a speed reading counts as a finding; speedMax is the level-flight top speed.
      dive_descent_ms: 20.0      # Descending faster than this vertical speed in m/s exempts a sample from the airspeed rule; a dive is gravity, not airframe or engine. A sample above gross_speed_factor counts regardless. 0 disables the exemption.
      gross_speed_factor: 1.6    # Multiplier on the airframe speed limit above which a sample counts regardless of vertical speed and a speed finding is critical immediately; 1.6x the airframe limit stands above any drag-limited dive and below a mach-9 cheat. At or below it the finding is statistical and escalates on repetition.
    displacement:                # Position jumps larger than the sample interval can plausibly cover.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: true                # Send the admin alert for a critical finding of this detector.
      screenshot: none           # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      margin: 1.4                # Multiplier on the displacement a sample interval can plausibly cover.
      max_gap_s: 5.0             # Seconds between two samples before the aircraft counts as unobserved; a longer gap resets the track and is never a displacement.
    gun_range:                   # Gun hits beyond the configured maximum range.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: true                # Send the admin alert for a critical finding of this detector.
      screenshot: none           # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      max_range_m: 10000         # Distance beyond which a gun hit is reported as a finding.
    hit_without_shot:            # Missile, rocket or bomb hits by a player with no shot event at all in the session; any prior shot clears the hit.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: true                # Send the admin alert for a critical finding of this detector.
      screenshot: none           # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      restart_grace_s: 180.0     # Seconds after ledger start or reset during which a non-gun hit with no shot event is not reported; a bot restarted mid-sortie starts with an empty ledger; gun hits are never gated by it.
    injected_spawn:              # Un-attributed births and weapons whose owner byte differs from their initiator's.
      enabled: true              # Evaluate this detector; false produces no incident row or alert.
      alert: true                # Send the admin alert for a critical finding of this detector.
      window_s: 10.0             # Seconds within which un-attributed births have to land to count as one incident.
      min_events: 5              # Un-attributed births inside the window that raise a critical incident.
      cooldown_s: 120.0          # Seconds after an incident before another one can be raised on the same server.
    unlimited_weapons:           # Ammo counts that rise in the air and shot events beyond the carried loadout.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: true                # Send the admin alert for a critical finding of this detector.
      screenshot: evidence       # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      warmup_s: 10.0             # Seconds after an air start during which a growing loadout is adopted into the baseline without a finding and shots are deferred until the warmup ends; a drop never lowers the baseline. 0 disables the warmup.
    immortal:                    # Hits on a player aircraft that do not reduce its damage meter.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: false               # Send the admin alert for a finding of this detector; it is statistical, so it never alerts.
      screenshot: evidence       # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      min_damage: 0.01           # Damage fraction (1 - life / life0) a hit has to raise by at least this much to count as real damage; a smaller rise counts as doing nothing.
      min_hits: 1                # Hits that each raised the damage meter by less than min_damage inside window_s that raise a statistical finding.
      window_s: 120.0            # Window over which the under-damaging hits have to land to count as one statistical finding.
      settle_s: 3.0              # Seconds after a hit during which the highest damage reading is taken as the damage the hit caused.
    allowed_weapons:             # Weapons carried or fired that the aircraft type's own DCS data does not allow.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: false               # Send the admin alert for a finding of this detector; it is statistical, so it never alerts.
      screenshot: evidence       # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      exemptions: {}             # Per-aircraft exemptions keyed by aircraft typeName; each value lists weapon typeNames, exact or case-sensitive shell patterns (*, ?, [seq]) over the full typeName. Aircraft not listed get no exemption; a flat list is ignored with one warning.
#       Su-27:                    # Example: the Su-27 and Su-33 may carry PL-12; an F/A-18C carrying PL-12 is still flagged.
#         - weapons.missiles.PL_12
#       Su-33:
#         - weapons.missiles.PL_12
      data_file: ""              # Path to an allowed-weapons JSON file used directly instead of generating one; empty generates the matrix from the DCS installation and the instance's mods (the shipped allowed_weapons.json is only the fallback when generation is impossible).

# optional, one section per instance; merged over DEFAULT
# Gotland:                       # instance name, as in nodes.yaml
#   samples_per_second: 10       # this instance only; DEFAULT keeps its own value
#   detectors:
#     envelope:
#       g_limit_default: 7.5     # override one tunable of one detector on this instance
```

`DEFAULT` applies to every instance, and an instance section merges over it. Every key is
optional: a missing key keeps the built-in default shown in this sample.

Each of the ten detector blocks has an `enabled` switch; every block except `fuel_flatline`
also has `alert`, which defaults to `true` except on the statistical `fuel_flatline`, `immortal`
and `allowed_weapons` blocks. Every block except `injected_spawn` has
`screenshot` (default `evidence` for `fuel`, `fuel_flatline`, `envelope`, `immortal`,
`allowed_weapons` and `unlimited_weapons`, `none` for the others), which selects what a finding
of that detector does: `none` no capture,
`evidence` stores the screenshot on the node with an `ac_screenshots` row, `alert` sends it with
the alert, `both` does both. `injected_spawn` has no `screenshot` key: its finding is a burst,
not a single player. The other keys are the tunables of that rule. The full key list with ranges
and descriptions is in the configuration reference at the bottom of this page, generated from
the schema.

### Alerts

By default an alert goes to the server's admin channel, then the audit channel; set the
top-level `channel` key to send every anti-cheat alert and screenshot to one channel.
`screenshots.channel` overrides the channel for takeoff screenshot alerts only; detector
screenshots and all normal detector alerts keep using the top-level `channel`.

- `alerts.enabled` is the master switch for admin alerts. Setting it to `false` stops the pings;
  evidence rows and review flags are still recorded.
- `alerts.mention` (default `true`) controls the admin ping on an alert. Setting it to `false`
  posts the alert without pinging admins; the message is still sent.
- `detectors.<name>.alert: false` silences one detector without disabling it: the finding is
  still detected and stored.
- `detectors.<name>.enabled: false` disables detection for that detector: no evidence row, flag
  or alert.
- `detectors.<name>.cooldown_s` is the minimum number of seconds between two findings of that
  detector for the same player. A finding inside the window is suppressed entirely: no evidence
  row, no flag and no alert.
- `alerts.cooldown_s` is the minimum number of seconds between two alerts for the same player
  and the same detector. It suppresses only the alert, not the evidence or the flag. It is
  independent of `detectors.<name>.cooldown_s`: a finding suppressed by the detector cooldown
  never reaches the alert layer, while an emitted finding still alerts unless
  `alerts.cooldown_s` says otherwise.

Only critical findings raise an alert. `fuel_flatline`, `immortal` and `allowed_weapons` are
statistical and never alert on their own, whatever their `alert` key is set to; an escalated
statistical finding is critical and alerts like any other critical finding. A burst of injected spawns is suppressed by
`detectors.injected_spawn.cooldown_s`, which counts from the last birth of the previous burst and
is separate from `alerts.cooldown_s`. The same cooldown spaces weapon-owner incidents.

### Takeoff screenshots

`screenshots.takeoff` (default `evidence`) selects what happens on a player's first takeoff after
connecting. An air start also counts: a birth while airborne (an air-spawned aircraft, whose first
airborne appearance of the session is that birth) captures the same way, since no runway takeoff
event follows it. The capture is taken once per connection session: a disconnect and reconnect
resets it, so the next takeoff is captured again. An air start followed by a landing and a runway
takeoff still captures only once per session.

The capture needs `advanced.server_can_screenshot: true` in that server's block of `servers.yaml`.
Without it the capture is skipped and one debug line is logged per server.

| Value | Behaviour |
|:------|:----------|
| `none` | No capture. |
| `evidence` | Store the image on the server's node and write an `ac_screenshots` row. |
| `alert` | Send the image to the admins as an attachment of an alert. |
| `both` | Store the image as evidence and send the alert. |

The alert channel of a takeoff screenshot is chosen in this order: `screenshots.channel`,
then the top-level `channel`, then the server's admin channel, then the audit channel. An
invalid `screenshots.channel` (not a positive channel id) logs one warning per server and
falls back to the top-level `channel`. Detector screenshot alerts are not affected: they stay
on the normal alert channel (top-level `channel`, then admin, then audit).

The evidence file is written to `Screenshots/anticheat/ac-<session_id>-<mission_time>.png`
under the server's home directory on its node, and one `ac_screenshots` row records the path,
session, player and mission time, plus its trigger: `kind` is `takeoff` or `detector`, and a
detector capture stores the `evidence_id` of the evidence entry it belongs to. Screenshot
delivery is independent of `alerts.enabled`: `alert` and `both` still send the image when
detector alerts are switched off.

The capture has a 10-second timeout. A timeout marks that player's connection unresponsive for the
rest of the connection session: no further takeoff or detector capture is attempted for that
account until it reconnects, and the timeout is logged once per connection. A capture is skipped
for a player the server does not list as an active player in a slot. A failed capture, read or
store is logged and leaves no row; a server-side capture that could not be delivered is kept
rather than deleted.

### Detector screenshots

Each detector block except `injected_spawn` has its own `screenshot` setting (`none`, `evidence`,
`alert` or `both`; default `evidence` for `fuel`, `fuel_flatline`, `envelope`, `immortal`,
`allowed_weapons` and `unlimited_weapons`, `none` for the other detectors). When a finding of that
detector fires, critical or statistical, the plugin captures a screenshot of the player for that
finding: a screenshot is captured per finding, so two findings of the same detector (for example
two `fuel_flatline` findings in one session) each get their own screenshot, stored with its
evidence id. Per-detector captures are independent of each other and of the takeoff screenshot,
so a `fuel` evidence capture and an `envelope` alert capture in the same session both happen.

The screenshot uses the same `server_can_screenshot` gate as the takeoff screenshot and the
same alert channel and `alerts.mention` handling. A capture is skipped for a player the server
does not list as active in a slot, and a timed-out capture marks that connection unresponsive,
so no further detector or takeoff capture is attempted until the player reconnects. Delivery is
independent of `alerts.enabled`
and of the detector's `alert` flag: `evidence` stores the image on the server's node with an
`ac_screenshots` row, `alert` sends it to the admins as an attachment, and `both` does both.
The screenshot alert is titled `Anti-cheat: <detector> screenshot` and its plain-text body
names the player, the server, the detector and the finding detail; the ordinary detector alert
is unchanged.

## Review

`/anticheat flags <server>` lists the open findings of one server — DCS Admin only. Findings are
grouped per player and session, and the score rises with every additional hit, so the queue is
ordered by weight rather than by time.

## Review in the console

The plugin contributes its own admin-console page at `/anticheat` — its review queue, grouped per
player, with the server incidents card below it. The sidebar entry is **Control > Anti-cheat**
(glyph `shield`). One finding at `/anticheat/finding/<id>` shows its evidence newest first, the
screenshot viewer and the decision form (Dismiss / Watch / Confirm plus an optional note);
evidence entries are numbered and structured event records stored in a detector's `measured`
block (such as `hit_without_shot`'s hit and shot events) render as a compact Events table
separate from the measured key/value list. Each screenshot is labelled `Takeoff` or its evidence
entry (`Entry 2`), with unlabelled legacy rows falling back to frame numbering. The footer links
to the anti-cheat plugin settings page (`/settings/plugin/anticheat`), not to a server
Configuration tab. `/anticheat/incidents` lists the server incidents. Nothing there bans, kicks
or messages a player.

Two capabilities gate the page: `anticheat.view` for the queue, a finding, the incidents, the
screenshots and the page stylesheet, and `anticheat.decide` for recording a decision. Both are
granted to `Admin` and `DCS Admin` and can be adjusted on the console's Access page.

Confirming a finding also stores the player's whole-flight Tacview clip when a Tacview recording
of that session matches: the clip is trimmed from the recording that covers the session, written to
`Tacview/evidence` under the server's home directory on its node, and listed on the finding page
with its recording, time window and created time. Each clip row links to a download route that
serves the stored `.acmi` file. Nothing is stored when Tacview is unavailable, when no recording
matches the session, or when the decision was not Confirm.

On Confirm the session's stored evidence is archived: every `ac_screenshots` and `ac_clips` row of
that session is moved to `Screenshots/evidences/` (`<instance home>/Screenshots/evidences/`) with
its file name kept (a `-<n>` suffix when the name is already taken) and its stored path updated.
A missing file is logged and its row keeps its path; a second confirm moves nothing.

## Data

Five tables, all prefixed `ac_`:

- `ac_sessions` — one row per player per connection session (`samples`, `mission_name`, `started`,
  `ended`). A row opens when the player connects and closes on disconnect; at mission end the
  server's open sessions are closed.
- `ac_evidence` — one immutable row per finding: detector, severity, mission time, measured,
  expected, human-readable detail.
- `ac_flags` — the review queue: one open row per player per session, with a score and a status.
- `ac_incidents` — the incidents that belong to no player (see `injected_spawn`): server, detector,
  severity, mission time, the raw event payload, and the candidate list. It has no ucid on purpose —
  both other stores require one.
- `ac_screenshots` — one row per stored screenshot: session, ucid, the file `path` on the
  server's node, mission time, the trigger `kind` (`takeoff` or `detector`) and the
  `evidence_id` of a detector capture.

Raw samples are not stored per row. 40 players at 5 Hz for a three-hour mission would be 2.2
million rows; the offline sweep against the server's track file is the place to re-analyse at
full rate.

### Retention cleanup

`retention_days` (default `30`, `0` keeps everything forever) bounds how long stored evidence is
kept. A daily task deletes `ac_screenshots` and `ac_clips` rows older than the cutoff together
with their files on the server's node (`Screenshots/anticheat` and the clip paths under
`Tacview/evidence`), and deletes closed `ac_sessions` rows older than the cutoff that have no
open or confirmed flag (which cascades their evidence, flags and media rows; the files of any
remaining screenshots or clips are removed too). A file that is already missing on the node is
tolerated and does not fail the pass.

The confirmed-evidence directory `Screenshots/evidences` is never touched by retention: no row or
file whose path lies under it is deleted, whatever the row's session status, and the path guard
matches both `/` and `\` separators. Evidence tied to a confirmed finding is kept permanently: a
session with a flag whose review status is `confirm` is never deleted, and its screenshot and clip
rows and node files survive every retention pass regardless of age. Only the confirmed status is
protected — `open`, `watch` and `dismiss` flags follow `retention_days` like noise (an `open` flag
still keeps its session row, as before, but not its media). The retention log line reports how
many screenshots, clips and sessions of confirmed findings were kept.

## Limits

- A client is authoritative for its own aircraft. Everything here evaluates what a client
  asserts, which is exactly why findings are evidence rather than verdicts.
- The airframe limits come from the DCS descriptor (`NyMax`, `speedMax`); some modded aircraft
  report no usable values and fall back to the configured defaults (`g_limit_default`,
  `max_speed_ms`).
- Sensor-picture detection (seeing what the aircraft could not see) is not implemented. It needs
  a probe of what the server can read about a client's sensor sources first.
- The client agent is a separate phase and is not part of this plugin yet.
