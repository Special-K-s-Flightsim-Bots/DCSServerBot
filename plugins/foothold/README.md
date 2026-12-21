# Plugin Foothold

The Foothold plugin adds **Setup → Foothold** to the DCSServerBot web console.
Select a server and open its Normal or WW2 Config directly. **Mission management**
lists installed mission files and provides downloads, updates and mission defaults.

## Test setup

Apply this overlay to a test checkout that already has Special K’s original v7 overlay
and compatible DCSServerBot development web console. Enable the plugin in
`config/main.yaml` using the existing `opt_plugins` list, then start the test bot using
its usual procedure.

```yaml
opt_plugins:
  - foothold
```

The plugin uses the bot’s existing web session, server scopes and Node file operations.
The built-in Admin and DCS Admin roles have `foothold.view` and `foothold.write` by
default. Scoped managers need the appropriate capability and server scope.
The editor needs no separate Foothold YAML file or database migration. The merged report reads
`config/plugins/foothold.yaml` (sample: `samples/plugins/foothold.yaml`, field reference:
`plugins/foothold/schemas/foothold_schema.yaml`) and creates no database tables.
Mission updates and the optional weapon catalog fetch require access to the Foothold GitHub releases.
They use the bot’s normal `aiohttp` dependency; no extra package has to be installed manually.
The Foothold report needs no extra dependency either.

## What the editor reads and writes

The installed mission list uses the release, mission version and map from the embedded
Config when available. If the map is missing, the plugin checks the mission theatre,
then the filename prefix. A single version in the filename fills missing version
fields for display only. Update checks still rely on the mission metadata.

The editor opens an existing Normal or WW2 Config without requiring an installed
mission. The editable file lives under the server instance’s `Missions/Saves`,
including when the mission itself is in a shared folder. Missions on an instance that
use the same Config variant share that Saves file. If it is missing, choose
**Create from mission** to use an installed mission or download a matching release.
Review the name and options before installation. **Import from file** can also use
a matching release as the starting point without installing the mission.
Config editing leaves the embedded Config intact.

The editor reads sections, help, lists, allowed values and conditions from
the Config’s own comments and `@gui` metadata. Some choices also come from the
fallbacks in `guimetadata.py`. Supported fields and table rows react to the Config's
visibility and lock rules while you edit. The CTLD Items grid shows linked
`MAX_AT_SPAWN` values in **Max saved** and keeps any values without a matching
CTLD item separately editable. PvP- and Era-specific rows follow their authored
conditions, including the independent Red CTLD setting. The PvP settings category
appears when PvP is enabled. If a matching `.gui.json` file sits beside the Config,
the editor reads its `CategoryOrder`, `HiddenCategories`, `CategoryLabels` and entry
labels. Without a category order, the editor uses the Manager's built-in order.
Unlisted categories follow in Lua file order. An explicit empty `CategoryOrder` list
keeps the Lua order throughout. Search settings by label or
Config key to open the corresponding category and tab. A linked key such as
`MAX_AT_SPAWN` opens its parent grid.

- **Frequencies** groups TACAN, band, ATC, ICLS and Link 4 by carrier. A dash means
  that carrier has no entry in the corresponding table.
- **CTLD** shows the two capability switches and four numeric limits per aircraft.
  **Logistics / Warehouse** previews supply and repair times as you change the multipliers.
- **AI Flights** and **Difficulty advanced** show the roles available in the Config.
  Switching sides or levels keeps pending edits. The **used** marker follows the linked
  difficulty setting. Player thresholds must increase from top to bottom.
- **Escort** offers checked CAP templates for eligible aircraft. An Era change can
  replace an unavailable template with the Config's preferred choice. PvP controls
  whether the Red column is shown, and the PvP escort setting can lock the table.
- **Callsigns** shows aircraft, callsigns and four IFF codes. Double-click a callsign
  or press F2 to rename it. IFF values retain leading zeroes.
- **Aircraft / Weapons** uses two lists. A check places the item in the named list
  on the right, such as **Allowed aircraft**, **Forbidden**, **Restricted** or **Capped**.
  Clear the check to move it back to **Available**.
  Required aircraft are enabled automatically. Hover over **Required** to see why.
  In PvE, open **Locations**, select a mission, add one or more weapon IDs, choose
  warehouses and click **Apply rules**. This stages the selection until **Save**.
  Switching to PvP excludes these edits from the save.

Choose **Apply Era defaults** to preview the affected checkbox values and category
badges. **Keep current rows** restores the pending manual values. An explicit row
edit takes precedence over an Era default. The two-pane weapons lists use
`foothold-weapon-catalog.json` for suggestions when available and accept manual IDs.

**Validate** checks the draft in place and leaves unsaved edits open.
**Save** validates the Lua 5.1 syntax and checks the revision of the file that the
editor opened. Updating an existing Config writes the previous file to a sibling
`.bak` first. The update stops if the backup fails. When two requests in the same
bot process target one Config, the second checks its revision again after the first
finishes. **Restore defaults**, **Apply preset**, and **Update Config** use
the same Config writer.

- **Restore defaults** lets you choose settings and supported scalar table rows
  from the embedded Config of the selected mission.
- **Presets** stores up to three named snapshots per instance and variant under
  `Missions/Saves/Foothold Presets/Normal` or `Missions/Saves/Foothold Presets/WW2`.
  Applying a snapshot from a different release uses matching scalar values.
- **Update Config → Update from MIZ…** reads a trusted Foothold mission on your
  computer or an installed mission on the selected server. Local files require
  mission upload permission. Only the embedded Config is used. This action leaves
  the mission folder and rotation alone. **Keep each instance's values** carries
  compatible settings into the mission's Config. **Use mission defaults** replaces
  the entire external Config, including the era.
- **Update Config → Update from Config File…** accepts a matching Normal or WW2
  UTF-8 Lua file up to 512 KB. The destination's rules determine which settings,
  keyed rows and supported cells can be copied. Lists, scripts and layout stay
  in place. A missing Config needs trusted mission defaults as its starting point.
  The bot checks syntax without running the uploaded Lua file.

The selected server is checked initially. Review a single destination to see
changes, choose individual values for a Lua import and return to the editor
after applying. For multiple destinations, review the server names, paths and
actions. A Lua import applies all compatible values to each selected Config.
Open each successful instance from the results. A destination that changed on
disk during review is skipped.

After a mission-based update, **NEW** highlights additions to an existing Config
in the editor. **View first addition** opens the relevant section. The bot keeps
these markers in memory for the saved revision. Saving another revision, cache
eviction or restarting the bot clears them. Creating a Config or importing
existing values from a Lua file does not mark settings as new.

## Mission updates

**Upload a mission** checks a local Foothold `.miz` before installation. In the
dialog, confirm the destination name, choose rotation options and optionally
review the Config update. Confirming installs the mission. If the Config is
updated or created, its editor opens automatically.

**Full mission download** reads a mission ZIP from the latest published
Lekas-Foothold release, verifies the asset digest, and writes the `.miz` to the
selected server’s Missions folder after confirmation. Review the name suggested
from this instance’s era, rename the copy if desired and optionally update the
external Config. Existing mission files are never overwritten. The optional Config
update runs only after installation. Check the result for both steps.

**Add to rotation** is off by default. When checked, the plugin requests the
Missions tab’s existing add action after installation, using the final filename.
It requires `missions.add`. Both uploads and downloads offer **Load it when the
server next starts** and **Load it now**. Both start unchecked. Loading now can
interrupt connected players. If a Config write fails, the plugin skips both load
requests. The bot uses the first entry as the start of an empty rotation.
Server autoscan can register a file independently. If adding fails after
installation, use **Missions → Add to the rotation** to retry with the saved file.

On **DCS Mission options**, leave **Keep package** selected to retain each original
setting, choose **Player choice** to remove a forced setting, or pick a value to
enforce. Extended F10 lets you set the view and visible layers for six roles.
Custom options change the new archive and can affect files-only eligibility.

**Files-only update** reads the latest release’s `foothold-files.json` and its
matching `Foothold-files-<tag>.zip`. The manifest identifies which mission
families and exact source archive hashes the publisher supports. The version
shown in the picker helps identify a mission. The SHA-256 of the entire selected
`.miz` decides files-only eligibility, including when two servers have
missions with identical names or version stamps.

When approved, the bot checks the published digest, the package contract, the
source script hashes and the mission resource keys. It then replaces the listed
embedded Lua members in a new, release-labelled `.miz`. The original mission,
the external Config in Saves and the server’s active mission selection stay as they
were. A source that was edited or repacked requires a full mission download.

## Test-bot walkthrough

From the bot checkout root, run the focused offline tests:

```console
python -m unittest discover -s tests -p "test_foothold_*.py"
```

1. Open **Setup → Foothold** using an admin and a scoped manager account. Confirm
   each account sees the expected servers and the scoped account can only use its granted actions.
2. Open each Config directly. Change one value and save. Check the
   selected instance’s Saves file and its `.bak`. Open the same Config in two
   tabs and confirm the second save asks you to reopen it.
3. Switch PvP on and off in a Normal Config and inspect CTLD Items and Max saved.
   Choose Coldwar with **Apply Era defaults**, check the changed categories, then
   check **Keep current rows** and Discard. Restore one value, then save and apply
   a preset. Import to a checked subset and check that only those instances changed.
4. In **Mission updates**, test a byte-identical published source listed in the latest
   manifest and a repacked copy of it. Verify the supported source produces a new
   `.miz` with its original intact and the repacked source is ineligible. Try a full
   mission download. Select the new mission explicitly in the test bot and verify it loads.

The web editor supports changes to existing linked Shop rows. Adding or removing
linked Shop items and the desktop's separate aircraft requirement review are still
desktop workflows. Standard grids accept one new row per table per save. Difficulty
levels can accept several new rows. Older escort tuples with a separate altitude
field need the desktop migration before they can be edited here.

## Foothold report

The plugin also posts the Foothold campaign report: one Discord message per configured server,
edited in place. It reads the Foothold saves (`foothold_*.lua`, `Foothold_Ranks.lua`) from the
server instance (also on remote agent nodes) and renders front-line progress, the Daily, Session,
Rank and Podium tables, Session History, punishment and blue-on-blue badges and pilot cards. Daily
resets, podium history, finished sessions and message ids are kept in small JSON files beside the
saves; no database is used.

Enable it in `config/plugins/foothold.yaml` (start from `samples/plugins/foothold.yaml`). Server
blocks sit under `DEFAULT` and the node/instance blocks described in the sample header; every
setting is described in `plugins/foothold/schemas/foothold_schema.yaml`.

An update cycle polls the saves folder's file metadata with one `node.list_files` call and only
pulls, parses and edits Discord when a save file's size or modification time changed, when the
rendered configuration or map changed, or when a trigger forces a refresh: the first cycle after
plugin load or for a newly seen server, a mission status change, the daily reset boundary,
`/fh_report update`, or a rotating multi-group `report_layout`. Unchanged cycles read no files
and make no Discord edit; files this plugin writes under `.fhc/fhr_*` are not part of the change
signature. Nodes without `list_files` (older DCSServerBot versions) fall back to reading the
files every cycle. A rotating multi-group `report_layout` disables the metadata change gate for
that server: every cycle refreshes because the table rotation itself is a change.

Slash commands (group `/fh_report`):

- `/fh_report player` — a player's rank, session and career stats (admins can look up another
  player by name).
- `/fh_report podium` — who held a given daily-history position between two dates.
- `/fh_report update` — admin: refresh the server's report embed now.
- `/fh_report sessions` — admin: the recorded sessions with filters and the pilots' results.
- `/fh_report session_close` — admin: end the running session now and start the next one.
- `/fh_report session_delete` — admin: delete a finished session from the history.
- `/fh_report session_reopen` — admin: make a finished session the running one again.
- `/fh_report session_edit` — admin: correct the map or the dates of a session.

## Code map

- `report.py` implements the Foothold report (saves parsing, ranking, embeds, `/fh_report` commands).
- `webui.py`, `templates/` and `static/foothold.js` implement the console flow.
- `configdoc.py`, `configrules.py` and `guimetadata.py` handle parsing, edits, rules and fallback choices.
- `configimport.py` merges compatible settings during an instance import.
- `missions.py` discovers mission and Config targets and uses the bot’s Node file operations.
- `missionoptions.py` reads and applies DCS options to reviewed full downloads.
- `releases.py` and `filesupdate.py` read release assets and produce verified mission copies.
- `weaponcatalog.py` fetches and caches weapon suggestions.
