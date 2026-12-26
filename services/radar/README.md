# Radar Service

The radar service draws a live moving map of a running DCS server. It reads the Tacview real-time
telemetry the bot already speaks and turns it into a map the website shows: every aircraft, ship and
weapon as it moves, over a baked theatre picture, filtered by the fog rule the mission enforces.

It runs on **every node**, next to the servers that node hosts, one reader per running instance. The
map page asks this service for the current picture; a server on a remote node is answered over the
service bus, so no component has to be installed beside DCS. The telemetry port is loopback-only
(the same port the Tacview recorder already uses), which is why the reader lives on the node and not
on the master.

## What the map shows

- **Tracks** — aircraft and ships, each with its position, altitude, heading, name, group and pilot.
  A track that stops being updated is still drawn: DCS sends nothing for a parked jet.
- **Trails** — a short history per track, so a heading reads as a line, not a dot.
- **Weapons** — missiles, bombs and projectiles, kept with a time-to-live and a hard cap so one
  strafing run cannot pin the process.
- **The theatre** — coastlines, relief, roads, rivers, towns and airfields, baked once per theatre
  (see [Baking a theatre](#baking-a-theatre)). The terrain is public: fog of war filters *tracks*,
  never the map itself.

Ground and sea contacts are stored but not drawn in this version.

## Configuration

The configuration is `config/services/radar.yaml`. The service reads telemetry for a node as soon as
that file exists; a reader is opened only for an instance whose `enabled` is `true`:

```yaml
# config/services/radar.yaml
DEFAULT:
  enabled: false              # Off by default: every enabled instance holds one socket open.
  sample_hz: 5                # How often the reader merges a telemetry frame into the store.
  publish_hz: 1               # How often a browser frame is produced.
  keyframe_ticks: 10          # A full picture (every track and trail) every N published frames.
  trail_samples: 15           # Trail dots kept per track.
  trail_seconds: 2            # Seconds between two trail dots of one track.
  stream_clients: 32          # Concurrent map streams the page accepts.
  weapons:
    enabled: true             # Publish missiles, bombs and projectiles.
    ttl_seconds: 30           # Seconds a weapon is kept after its last update.
    max: 2000                 # Hard cap; the oldest weapon is evicted first.
  viewers:                    # Policy: who may see what. Never widens past the mission's own view,
                              # except the explicit unslotted and gci overrides.
    unslotted: mission        # mission | all | blue | red - what a viewer not in a slot sees
                              # (signed in or not): mission follows the mission's F10 view.
    f10_fallback: allies_only # Applied when the mission enforces no F10 view.
    gci:                      # The controller grant: a widening exception to the mission's view.
      roles: []               # Discord role NAMES that carry the grant.
      ucids: []               # UCIDs that carry the grant.
      view: all               # all | allies
  host: null                  # Route telemetry elsewhere; the per-node reader stands down.
  port: null                  # Override the instance's tacviewRealTimeTelemetryPort.
  theatre_assets: radar       # Root directory of the built map tiles.

MyNode:                       # Node name, as written in nodes.yaml.
  MyDCSInstance:              # Instance name, as in nodes.yaml.
    enabled: true
    viewers:
      unslotted: mission
```

Every key:

| Key | Type | Default | Meaning |
|:----|:-----|:--------|:--------|
| `enabled` | bool | `false` | Read this instance's Tacview real-time telemetry. One socket and one reader task per enabled instance. |
| `sample_hz` | float | `5` | How often the reader merges a telemetry frame into the store. `0` merges every frame. |
| `publish_hz` | float | `1` | How often a browser frame is produced. `0` produces one per pull. |
| `keyframe_ticks` | int | `10` | A published frame is a full keyframe (every track and its trail) every N frames. |
| `trail_samples` | int | `15` | Trail dots kept per track. |
| `trail_seconds` | float | `2` | Seconds between two trail dots of one track. |
| `stream_clients` | int | `32` | Concurrent map streams the page accepts. Past the cap a stream closes after its keyframe and the browser retries. |
| `weapons.enabled` | bool | `true` | Publish weapons at all. |
| `weapons.ttl_seconds` | float | `30` | Seconds a weapon is kept after its last update. |
| `weapons.max` | int | `2000` | Hard cap on stored weapons; the oldest is evicted first. |
| `viewers.unslotted` | `mission` \| `all` \| `blue` \| `red` | `mission` | What a viewer who is not in a slot sees, signed in or not. `mission` follows the mission's F10 view (`All` shows everything, every narrower view shows the map only); `all` / `blue` / `red` override the mission's view for every unslotted viewer. |
| `viewers.f10_fallback` | `all` \| `allies_only` \| `own` \| `map` | `allies_only` | The rule applied when the mission enforces no F10 view. |
| `viewers.gci.roles` | list of str | `[]` | Discord role names that carry the controller grant. |
| `viewers.gci.ucids` | list of str | `[]` | UCIDs that carry the controller grant. |
| `viewers.gci.view` | `all` \| `allies` | `all` | What the grant widens to. |
| `host` | str \| null | `null` | Read telemetry from this host instead of `127.0.0.1`. The per-node reader stands down for this instance. |
| `port` | int \| null | `null` | Override the instance's `plugins.Tacview.tacviewRealTimeTelemetryPort`. |
| `theatre_assets` | str | `radar` | Root directory of the built map tiles. |

The telemetry port and password are **not** set here: they come from the instance's own
`plugins.Tacview` options (`tacviewRealTimeTelemetryPort` / `tacviewRealTimeTelemetryPassword`), the
same values the Tacview extension writes and the recorder connects to.

**Per-server overrides.** Settings are read the way every service's are: `DEFAULT`, then a block
named for the node, then a block named for the node *and* the instance. The instance block wins over
the node block, which wins over `DEFAULT`. The schema refuses a key that is not listed above, so a
typo cannot silently disable the feature.

## Placing a new theatre

A theatre's square — its north-west corner and the metres it covers — is derived from the terrain's
own `beacons.lua`, which DCS ships in plain text:

```bash
python services/radar/cli/make_manifest.py --terrain Kola --beacons "<DCS>/Mods/terrains/Kola/beacons.lua"
```

The outermost airfields are taken, `--leeway` metres (default 50 km) are added around them, and the
result is snapped to the power-of-two square and tile grid the reader requires. Without `--write` the
manifest is printed for a look; `--write` stores `<out>/<terrain>/manifest.json` — beside the tiles it
describes, in the tile root. The projection itself cannot be derived from the airfields and stays one
line in `services/radar/projection.py`.

Nothing generated is in the repository. A manifest is derived from the installation it will be served
for, and it records the fingerprint of the airfield/town set it came from: after a DCS update that
adds or moves an airfield, or enlarges a map, that fingerprint changes and the bake rebuilds that
theatre's tiles on the next start. The downloaded sources are reused, so only the tiles are cut again.

## When the service does anything

The moving map is a page of the public site, so the service follows the page: it only starts its
worker when an **enabled site links `radar` in its menu**. Without that entry it logs one line and
stays idle — no telemetry sockets, no scans, no bake. A node that carries no site block at all keeps
its configured behaviour instead of guessing, which is what a cluster node with only its own
configuration needs.

`auto_bake` (default `true`) builds the tiles of every terrain installed on this node when the
service starts: the installation is read from `nodes.yaml` (`DCS/installation`), then any instance
that carries its own, the terrains from `Mods/terrains/*`, and a terrain without a manifest — or one
whose fingerprint no longer matches — gets a fresh manifest derived from its airfields. The tiles are
cut in a child process. A restart continues with the
theatres still missing tiles; until they exist the page says the base map is being built.

## Downloading tiles instead of baking them

A bake is mostly waiting: the public Overpass endpoints answer a 2-degree cell at a time, and a
theatre needs dozens of them. An installation that already has the tiles can publish them, and every
other installation downloads a few tens of megabytes instead of spending hours.

```bash
python services/radar/cli/make_pack.py --root radar --out dist          # every baked theatre
python services/radar/cli/make_pack.py --root radar --out dist --theatre Kola
```

That writes one `radar-<theatre>-<hash>.zip` per theatre plus `packs.json`, which lists each pack's
file, size, sha256 and the terrain fingerprint it was cut for. Upload the zips and the index side by
side and point the service at the index:

```yaml
DEFAULT:
  packs_url: https://example.org/radar/packs.json
```

The index is resolved relative to its own URL, so the zips can live anywhere beside it. A pack is
downloaded, checked against its sha256, and only installed when its fingerprint matches the one this
installation computes from its own `beacons.lua` — a pack cut for another version of the map is
refused and that theatre is baked instead. With `packs_url` set, a fresh installation spends a
minute per theatre instead of hours.

## Baking a theatre

A theatre's tiles are cut once, offline, from public sources — you do not need a DCS installation to
build them:

```bash
python services/radar/cli/build_tiles.py
```

By default this bakes **Caucasus**, using a cache under `.cache/radar` so a re-run needs no network.
Useful options:

| Option | Meaning |
|:-------|:--------|
| `--theatre NAME` | Which theatre to bake (default `Caucasus`); its manifest is read from `<out>/manifest.json`. |
| `--airbases PATH` | Path to the terrain's `Beacons.lua`, to draw the airfield layer. |
| `--levels 0 1 2` | Bake only these zoom levels (default: every level the manifest lists). |
| `--no-roads` / `--no-rivers` | Skip the road / river overlay. |
| `--write-manifest` | Update the manifest's `source` block and `checksum` after the bake. |
| `--out DIR` | The theatre's tile directory (default `<repo>/radar/<theatre>`). |
| `--render out.png` | Write a mosaic PNG of one level, to check the bake by eye. |
| `--cache DIR` | Where the fetched sources are cached (default `.cache/radar`). |

Cells and terrain tiles are fetched several at a time (`OVERPASS_WORKERS`, `DEM_WORKERS` in
`build_tiles.py`): the cost of a bake is round-trip latency, not drawing. The public Overpass
endpoints still throttle under load (HTTP 429/504), which is why a published pack beats a bake.

A source that cannot be fetched is reported on stdout and recorded as `partial` in the manifest; the
bake never invents a layer. Adding a second theatre is a new manifest plus a pipeline run — no code
changes, because the client reads its levels from the manifest.

## Where the tiles live

Tiles are written to `<install>/radar/<theatre>/<z>/<tx>/<ty>.png`, beside `reports/` and `export/`
at the installation root. The directory is generated data and is not kept in the repository. Build
them on the node that serves the page.

The page serves tiles through its own route (`/radar/tiles/<z>/<tx>/<ty>.png`), public, with a strict
allowlist from the manifest: only a level the manifest lists and an in-range tile index are served,
everything else is a `404`. Tiles are cached `immutable` for a year.

## What a viewer sees

The mission's own F10 view is the ceiling for a viewer in a slot; the operator's `viewers` policy
is the floor. They are combined with the stricter of the two, never widened by `or` — except where
the operator states an explicit override: `viewers.unslotted` (below) and the GCI grant.
The mission's stored `optionsView` value is normalised as follows:

| Stored `optionsView` | Meaning | Normalised |
|:---------------------|:--------|:-----------|
| `optview_all` | All | All tracks |
| `optview_allies` | Allies Only / Fog of War | Allies only |
| `optview_onlyallies` | Allies Only / Fog of War | Allies only |
| `optview_myaircraft` | My A/C | Your aircraft only |
| `optview_onlymap` | Map Only | Map only |
| `optview_extended` | Extended (per-role table) | Pilot entry; every other viewer is map-only |
| absent | not enforced | `viewers.f10_fallback` |
| anything else | unknown | Map only (fail-closed) |

For each normalised view, what the four viewer kinds receive:

| Viewer | All | Allies | Own | Map |
|:-------|:----|:-------|:----|:----|
| **Not in a slot** (not signed in **or** signed in — the same rule) | all tracks and weapons | nothing (no coalition to narrow to) | nothing | nothing (map only) |
| **In a slot** | all tracks | own coalition + neutrals; no enemy tracks or weapons | own aircraft only | nothing |
| **GCI grant** | all tracks | own coalition + neutrals **plus** all enemy tracks | all tracks | all tracks |

**`viewers.unslotted`** is the one override for viewers who are not in a slot. `mission` (the
default) follows the mission's F10 view: the all-tracks picture under `All`, the map only under any
narrower view. `all`, `blue` or `red` ignore the mission's view and show that picture to every
viewer who is not in a slot, signed in or not: `all` shows every track and weapon, `blue` / `red`
their coalition's tracks, weapons and neutrals with its callsigns (enemy tracks are absent).

Neutrals (terrain objects) are always visible to a slotted viewer. The map layer — tiles, airfield
names and the outline — is served to everybody, including under `Map`. The page prints the rule in
force (e.g. "Fog of war - allies only" / "Fog of war - map only" / "Blue tracks only (public)"),
so a viewer who sees nothing knows why.

An unknown `optionsView` value, or an `optview_extended` whose pilot entry hides a unit layer the
radar cannot name, is downgraded (map-only, or allies-only respectively) and logged once, naming the
server — a guess here could be exactly the enemies the rule protects.

## If the map is empty

Three symptoms cover almost everything an operator will hit:

- **No map, "Base map tiles are being built".** The theatre's tiles do not exist yet. `auto_bake`
  starts on the first service start (see the log lines `Radar bake: ...`); to cut them by hand, run
  `python services/radar/cli/build_tiles.py` on the node that serves the page (see
  [Baking a theatre](#baking-a-theatre)).
- **`RECONNECTING` / `unreachable`.** The reader cannot reach the telemetry port. Check that
  Tacview's real-time telemetry is enabled on the instance and that the port and password
  (`tacviewRealTimeTelemetryPort` / `tacviewRealTimeTelemetryPassword`) match. The reader retries with
  a backoff of 1, 2, 5, 10, 30, 30… seconds and logs once per state change.
- **No tracks, but a map.** DCS is not exporting the telemetry, or the fog rule is hiding them. Check
  the instance's Tacview options (`tacviewModuleEnabled` and `tacviewRealTimeTelemetryEnabled`); the
  page states which fog rule is in force when it hides tracks.

A stopped instance keeps its last picture readable; a restart resumes it. A node that stops
answering leaves the master serving the last snapshot, marked with its age.

## Multi-node

The reader runs per node, so a map is available for a server on any node: the node that hosts the
instance opens the telemetry socket next to DCS (loopback only), and the master pulls the current
picture over the service bus when a browser asks for it. Nothing needs to be installed beside DCS. An
operator who routes telemetry to the master sets `host:` (and optionally `port:`) for that instance,
and the per-node reader stands down — a topology change stays a configuration change.
