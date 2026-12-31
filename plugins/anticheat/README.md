# Anticheat plugin

Behavioural cheat detection for DCS servers. It samples every player aircraft from the mission
environment, evaluates the samples against physics and event-correlation rules, and stores what
it finds as evidence for a human to review.

**It never sanctions anybody.** There is no automatic ban, kick or score change in this plugin:
a finding is a row, an alert and a review flag. The decision is a person's.

## What it detects

| Detector | Severity | Rule |
|---|---|---|
| `fuel` | critical | fuel rises in the air by more than the gauge's resolution with no tanker contact, ground refuel or new aircraft to explain it |
| `fuel_flatline` | statistical | fuel does not move at all while the aircraft is flying, above the 5 % glide floor |
| `envelope` | critical / statistical | a turn rate implying a load factor above the DCS airframe limit, sustained, or a true airspeed above the DCS airframe speed limit; a marginal overspeed is statistical and escalates on repetition |
| `displacement` | critical | a position jump larger than the sample interval can plausibly cover |
| `gun_range` | critical | a gun hit beyond the configured maximum range |
| `hit_without_shot` | critical | a missile, rocket or bomb hit with no launch of that weapon in the window |
| `injected_spawn` | critical | `S_EVENT_BIRTH` events with no initiator at all, or a weapon whose owner byte differs from its initiator's owner byte on `S_EVENT_SHOT`, `S_EVENT_HIT` or `S_EVENT_KILL`: objects created outside the mission |
| `unlimited_weapons` | critical | an ammo count that rises in the air above the takeoff baseline, or more shot events of a weapon than the loadout carried |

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

### Escalation

Every statistical finding is counted per `(player, detector)` within the player's connection
session. The third statistical finding of the same detector for the same player — and every
one after it — is raised as critical instead, its detail prefixed `repeated 3x in this session:
`. The count clears on a player disconnect or reconnect and on mission load; it survives a
respawn, because the lifecycle track reset is not a new connection session. Critical findings
are never counted or demoted.

### Fuel flatline

A fuel reading that does not change by more than `1e-6` over
`detectors.fuel_flatline.window_s` (default 60 s) while the aircraft is airborne above 60 m/s is
a statistical finding. A reading at or below the glide floor of `0.05` (5 % of a full tank) is
legal and never a finding: an empty tank has nothing to burn, and a jet with flamed-out engines
gliding on residual fuel keeps its last reading. The floor is a built-in constant, not a config
key.

### Displacement

Displacement is an airborne term only: both the current sample and the previous one must be
`in_air` before positions are compared. A jump is only compared between two samples of the
same flight: the same unit id, the same
aircraft type, a living airframe and a gap no longer than `detectors.displacement.max_gap_s`
(default 5 s). A longer gap, a type change or a restored life (a dead airframe alive again)
resets the track and the frame starts a fresh baseline, so a respawn, a new aircraft or a
sampling gap never becomes a displacement finding. An `S_EVENT_BIRTH` for a player, a
connect or a disconnect resets that player's track as well.

### Hit without shot

A hit matches a launch by the weapon object id DCS puts in the event payload when it is present
in multiplayer (it is sometimes nil there). When the ids differ or either side has no id, matching
falls back to the weapon name, punctuation-insensitively: both names are lowercased and every
character outside `a-z0-9` is dropped, so `AIM-9X` matches `AIM_9X`. An empty name on either side
counts as a match: an unknown hit weapon is never a finding.

`detectors.hit_without_shot.window_s` (default 180) is the correlation window: a launch stays
paired with the impact that follows it for the whole window. Set it above the flight time of the
longest guided weapon in play — an AIM-120, AIM-54 or glide bomb can fly for well over a minute,
and a shorter window turns every late impact into a finding.

`detectors.hit_without_shot.restart_grace_s` (default 180) is a grace period after the ledger is
created or reset. Inside it, a non-gun hit without a matching shot is not reported: a bot
restarted mid-sortie starts with an empty ledger, so launches that happened before the restart
are missing. Keep it at least as long as `window_s`: a weapon launched before the restart can
still be in flight when the bot is back, and the grace is what covers its impact. A gun hit is
never gated by the grace; it is still checked by range.

### Unlimited weapons

The ammo loadout is sampled every `ammo_sample_seconds`. A snapshot on the ground is a fresh
baseline and clears the shot counters; the first snapshot in the air after a ground sample is
the takeoff baseline, so a rearm finished just before wheels-up is never reported as a rise.
After that the airborne baseline stays fixed: a weapon count above it is a finding, and more
`S_EVENT_SHOT` events of a weapon than the baseline carried is a finding.

`detectors.unlimited_weapons.warmup_s` (default 10) is a grace period after a new aircraft
unit id first appears. While it runs, no count-rise finding is reported, so an air start whose
first sample catches an empty or partial loadout before DCS populates it is not flagged. Shot
counts are never gated by the warmup: a shot is a real event. Setting `warmup_s` to `0`
disables the grace.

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
`initiator.object_id`). The rule is a direct comparison: the weapon's owner byte must equal the
initiator's owner byte (`1` for AI on both sides). A weapon with owner byte `1` fired by a
player initiator is a mismatch, as is a weapon whose owner byte names another owner. A weapon
whose owner byte differs from its initiator's is recorded as one `ac_incidents` row and raised
as one alert carrying the weapon name and id, the weapon owner byte, the initiator's object id
and owner byte, and the firing unit (candidate only, not proof). A weapon id is checked once,
so the hit or kill that follows its shot does not repeat it.

The weapon rule is not burst-tolerant: unlike a lone unattributed birth, one such weapon is
already a contradiction. `detectors.injected_spawn.cooldown_s` is the server-level cooldown
between two weapon incidents. A payload without a usable integer weapon id or initiator object
id never produces a finding; an `S_EVENT_KILL` whose weapon object is absent from the event
carries only the weapon name and is skipped. `S_EVENT_KILL` carries `initiator.object_id` and,
when DCS provides `event.weapon`, `weapon.id` through the same missionstats forwarding as the
other events.

**Neither incident opens a flag, and neither accuses a player.** The birth evidence is that
units appeared, not who made them appear; its alert carries the accounts that were connected
and in no aircraft (`slot == -1`) at that instant: a spectator leaves no slot-log footprint, so
this is the only handle the logs give. The weapon incident records the firing unit in its
payload as a candidate. Treat both as a starting point for a human, never as proof.

## Install

1. Copy `plugins/anticheat/` into the bot's `plugins/` directory.
2. Add `anticheat` to `opt_plugins` in `config/main.yaml`.
3. Create `config/plugins/anticheat.yaml` (generated from `schemas/anticheat_schema.yaml` by the
   config tool, or written by hand — see the sample below).
4. Restart the bot. The database tables are created on first load; no manual SQL is needed.

The mission side needs `mission` in the DCS setting `allow_dostring_in` (the same prerequisite
the MissionStats plugin already relies on). `lua/commands.lua` and `lua/callbacks.lua` are
installed into the DCS installation automatically on plugin load.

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
      gauge_floor: 0.001         # Rise above the fuel gauge's own resolution, as a fraction of capacity, that counts as a finding.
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
      screenshot: none           # What a critical finding of this detector does: one of none/evidence/alert/both.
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
    hit_without_shot:            # Missile, rocket or bomb hits with no matching launch; weapon id first, normalised name as fallback.
      enabled: true              # Evaluate this detector; false produces no evidence row, flag or alert.
      alert: true                # Send the admin alert for a critical finding of this detector.
      screenshot: none           # What a critical finding of this detector does: one of none/evidence/alert/both.
      cooldown_s: 30.0           # Minimum seconds between two findings of this detector for one player.
      window_s: 180.0            # Seconds a launch stays correlated with the impact that follows it; keep it above the longest guided-weapon flight time.
      restart_grace_s: 180.0     # Seconds after ledger start or reset during which a non-gun hit with no matching shot is not reported; keep it at least window_s (a weapon launched before a restart can still be in flight); gun hits are never gated by it.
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
      warmup_s: 10.0             # Seconds after a new aircraft first appears during which a rise in the air is not reported while DCS populates the loadout; shot counts are never gated. 0 disables the warmup.

# optional, one section per instance; merged over DEFAULT
# Gotland:                       # instance name, as in nodes.yaml
#   samples_per_second: 10       # this instance only; DEFAULT keeps its own value
#   detectors:
#     envelope:
#       g_limit_default: 7.5     # override one tunable of one detector on this instance
```

`DEFAULT` applies to every instance, and an instance section merges over it. Every key is
optional: a missing key keeps the built-in default shown in this sample.

Each of the eight detector blocks has an `enabled` switch; every block except `fuel_flatline`
also has `alert`, which defaults to `true` there. Every block except `injected_spawn` has
`screenshot` (default `evidence` for `fuel`, `fuel_flatline` and `unlimited_weapons`, `none` for
the others), which selects what a finding of that detector does: `none` no capture,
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

Only critical findings raise an alert. `fuel_flatline` is statistical and never alerts, whatever
its `alert` key is set to; an escalated statistical finding is critical and alerts like any
other critical finding. A burst of injected spawns is suppressed by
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
session, player and mission time. Screenshot delivery is independent of `alerts.enabled`:
`alert` and `both` still send the image when detector alerts are switched off.

The capture has a 10-second timeout. A failed capture, read or store is logged and leaves no row;
a server-side capture that could not be delivered is kept rather than deleted.

### Detector screenshots

Each detector block except `injected_spawn` has its own `screenshot` setting (`none`, `evidence`,
`alert` or `both`; default `evidence` for `fuel`, `fuel_flatline` and `unlimited_weapons`, `none`
for the other detectors). When a finding of that detector fires, critical or statistical, the
plugin captures a screenshot of the player once per connection session per detector: a
disconnect and reconnect
resets it, so the next finding of that detector is captured again. Per-detector captures are
independent of each other and of the takeoff screenshot, so a `fuel` evidence capture and an
`envelope` alert capture in the same session both happen.

The screenshot uses the same `server_can_screenshot` gate as the takeoff screenshot and the
same alert channel and `alerts.mention` handling. Delivery is independent of `alerts.enabled`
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
takeoff screenshot viewer and the decision form (Dismiss / Watch / Confirm plus an optional note);
`/anticheat/incidents` lists the server incidents. Nothing there bans, kicks or messages a player.

Two capabilities gate the page: `anticheat.view` for the queue, a finding, the incidents, the
screenshots and the page stylesheet, and `anticheat.decide` for recording a decision. Both are
granted to `Admin` and `DCS Admin` and can be adjusted on the console's Access page.

Confirming a finding also stores the player's whole-flight Tacview clip when a Tacview recording
of that session matches: the clip is trimmed from the recording that covers the session, written to
`Tacview/evidence` under the server's home directory on its node, and listed on the finding page
with its recording, time window and created time. Each clip row links to a download route that
serves the stored `.acmi` file. Nothing is stored when Tacview is unavailable, when no recording
matches the session, or when the decision was not Confirm.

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
  server's node, and mission time.

Raw samples are not stored per row. 40 players at 5 Hz for a three-hour mission would be 2.2
million rows; the offline sweep against the server's track file is the place to re-analyse at
full rate.

## Limits

- A client is authoritative for its own aircraft. Everything here evaluates what a client
  asserts, which is exactly why findings are evidence rather than verdicts.
- The airframe limits come from the DCS descriptor (`NyMax`, `speedMax`); some modded aircraft
  report no usable values and fall back to the configured defaults (`g_limit_default`,
  `max_speed_ms`).
- Sensor-picture detection (seeing what the aircraft could not see) is not implemented. It needs
  a probe of what the server can read about a client's sensor sources first.
- The client agent is a separate phase and is not part of this plugin yet.
