# Plugin Foothold

The Foothold plugin adds **Setup → Foothold** to the DCSServerBot web console.
Select a server and open its Normal or WW2 Config directly. **Mission management**
lists installed mission files and provides downloads, updates and mission defaults.

## Installation

Enable the plugin in `config/main.yaml` using the `opt_plugins` list:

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
editor opened. Updating a Config replaces it without creating a backup.
When two requests in the same bot process target one Config, the second checks
its revision again after the first finishes. On a non-master node a contended save fails after
the node's `database.lock_timeout` (default 30 seconds) instead of waiting indefinitely.
**Restore defaults**, **Apply preset**, and **Update Config** use the same Config writer.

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
  UTF-8 Lua file up to 512 KB. With mission upload permission, choose a trusted
  release Config. It supplies the new layout, scripts and defaults. Each instance
  keeps its own era and compatible settings. Without mission upload permission,
  this action only copies editable values into the destination, which can include
  the era. Hidden or locked settings are skipped. Use an installed MIZ to upgrade
  the release in that case.

The selected server is checked initially. Review a single destination to see
changes and return to the editor after applying. For multiple destinations,
review the server names, paths and actions.
Open each successful instance from the results. A destination that changed on
disk during review is skipped.

The bot checks Lua 5.1 syntax without running the Config. For invalid input it
tries limited repairs to literal table entries and missing table separators.
If the result still fails the syntax check, the Config stays unchanged.

After an upgrade, **NEW** highlights additions to an existing Config in the
editor. **View first addition** opens the relevant section. The web manager
and verified automatic updates keep the identifiers in a small `.new.json`
file beside each Config. Starting the bot or reloading Foothold clears
these markers. For remote instances that connect later, the first Config
read clears markers from before startup and keeps newer ones.
With write access, leaving a category or closing the editor clears **NEW**
for the category you viewed, including its tabs and rows. Other categories,
instances and Config types keep their markers. **Mark additions as reviewed**
clears the remaining markers for this Config. Neither action saves your edits.
Saving a different revision also clears the highlights. Creating a Config or
copying individual values does not mark settings as new.

The incoming Config supplies the install rules. For keyed tables,
`mergeRows` keeps compatible player rows and adds release rows.
`replaceTable` uses the incoming set of keys and keeps compatible choices
for matching keys. `keepTable` preserves the instance table and `forceValue`
uses the incoming value.

New AI aircraft follow the instance era. A Modern-only aircraft starts
unticked in Coldwar. Existing selections keep their saved values. For visible
aircraft lists with `commentWhenVisible`, new items start unticked. Verified
updates also check the previous published Config when it matches the instance
release, so a deleted aircraft does not reappear as a new addition.

The web editor supports changes to existing linked Shop rows. Adding or removing
linked Shop items and the desktop's separate aircraft requirement review are still
desktop workflows. Standard grids accept one new row per table per save. Difficulty
levels can accept several new rows. Older escort tuples with a separate altitude
field need the desktop migration before they can be edited here.

## Mission updates

**Upload a mission** checks a local Foothold `.miz` before installation. In the
dialog, confirm the destination name, choose rotation options and optionally
review the Config update. Confirming installs the mission. If the Config is
updated or created, its editor opens automatically.

**Full mission download** reads a mission ZIP from the latest published
Lekas-Foothold release, verifies the asset digest, and writes the `.miz` to the
selected server’s Missions folder after confirmation. Review the name suggested
from this instance’s era and rename the copy if desired. Existing mission files
are never overwritten. Uploads and downloads start with the Config update
checked. Uncheck it to leave the external Config alone. The bot checks the merge
before installation and writes the Config only after the mission is installed.

Full downloads use the packaged warehouses by default. To carry over stock
and dynamic spawn assignments, select **Keep warehouses from an existing mission**
and choose a compatible mission on this instance. This applies to each weather
copy of the download. The bot checks the source again before installation.

After you confirm a download, **Creating copies** shows the server and output
files. If you choose **Load it now**, the load result appears separately.

**Add to rotation** is off by default. When checked, the plugin requests the
Missions tab’s existing add action after installation, using the final filename.
It requires `missions.add`. Both uploads and downloads offer **Load it when the
server next starts** and **Load it now**. Both start unchecked. If a Config
write fails, the plugin skips both load requests. The bot uses the first entry
as the start of an empty rotation.
Server autoscan can register a file independently. If adding fails after
installation, use **Missions → Add to the rotation** to retry with the saved file.

**Load it now** runs extensions by default, like `/mission load`. If players
are connected, choose **Load now** to interrupt the mission or **Load when
empty or at next restart** to wait. The latter requires Scheduler and permission
to set the start mission. It sets the next start mission and keeps your extension
choice for the queued load when the server empties. A separate server restart
uses the normal startup settings. If players join during installation without
confirmation to interrupt them, the bot keeps the installed mission and skips
the immediate load.

During **Review installation**, the default is one mission with the packaged
weather, start time and DCS options. On **DCS Mission options**, check **Enforce**
to set a value for everyone or clear it for player choice. Extended F10 lets you
set the view and visible layers for six roles. Save a preset to reuse those options.

On **Weather & time**, enable **Use saved weather and time profiles** to create
one to five copies. Each profile can change static weather, the date or the local
start time independently. Ground and 1,600 ft wind speeds are linked. The two
upper layers are independent. Review the filenames before installing. All copies
use the same DCS options and share one Config update. If adding to rotation, choose
which copy to load now or at the next start. Custom files can lose files-only
eligibility because their contents change.

Both tabs offer **Import from MIZ** for an installed Foothold mission on the
selected server or a local `.miz`. Import reads only the settings for that tab.
Saved profiles and presets are shared across the bot's instances in
`foothold/mission-profiles.json` under the bot's configuration directory.
The destination node supplies the available cloud and ice halo presets.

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
were. For an edited or repacked mission, check **Update missions** below.

## Update missions across servers

In **Mission management**, **Update available** means the release offers an update
for that map and version. **Updated copy exists** means the expected filename for
the latest release is already in this mission's folder with matching map, Config
type and version. **Review selected missions** checks the actual file, including
any custom edits. **Full download required** means there is no matching
update in the bulk catalog. A failed catalog check shows **Update check unavailable**.

Open **Foothold manager → Mission management → Update missions**. You can also
start from **Mission updates**. The account needs Foothold write access. Only
servers in scope appear. Choose individual missions or **Select all candidates**,
then **Review selected missions**. Keep the tab open during checking and copying.

The bot uses the Publisher's `foothold-mission-updates-v2.json` on the latest
release. If it is absent, the bot uses `foothold-mission-updates.json`.
An invalid v2 catalog stops the review.
Both the older and current map ZIPs must still be available at their recorded
release tags with matching checksums. The bot downloads each pair once per
transition in the review. The mission's embedded stamps identify a candidate.
The bot checks the protected mission data, script contents and resource keys
against the original before allowing a copy.

Both the web Manager and auto-updater prefer the matching `.dcssb/*.miz.orig`.
If it is missing, they read the active MIZ, including tables saved by MizEdit.
A different way of writing the same Lua data does not require approval.
Presets that change protected settings can still require manual review.

* The copy stays in the same folder. A single version in the filename is updated
  and a custom name without that version gets a version suffix. Existing files
  and bot backups block the destination.
* Files-only updates keep local warehouses by default. In the web Manager, select
  **Use warehouses from the new mission** for each copy that should receive
  the release stock and dynamic spawn assignments. If a linked aircraft type
  or group is missing, clear the option and review again. Automatic updates
  keep local stock. Removing a unit also removes its warehouse entry.
* The copy keeps local briefings, images, weather and options.
  When a release changes the mission layout, the bot verifies the original
  groups, triggers and zones before applying the approved changes. These can include
  ground movements, transfers within a coalition, new AI groups and changes
  to the radius of circular zones. The copy keeps the original aircraft
  failure settings when DCS adds disabled defaults to a release.
* The bot updates verified script references, including MOOSE renames. It keeps
  separate custom Lua scripts with unique resource keys and warns you to test
  them. It does not run them to check compatibility. Conflicting keys, changed
  Foothold scripts or an incompatible embedded Config can block a copy.
* If you edited the Config inside a mission, review the warning and tick
  **Replace the embedded Config in the new copy** for that mission to proceed.
  The original keeps your edits. The new copy uses the release defaults.
  The shared Config in Missions/Saves is updated separately as described below.
* **Create verified copies** keeps the original missions. After a new copy is
  verified, the web manager automatically merges its Config into the instance's
  Saves folder, keeping compatible settings and adding new defaults. It creates
  missing Configs and writes each Normal or WW2 Config once without a backup.
  Review alone writes nothing. A successful update of one Config opens the
  editor with additions marked **NEW**. For multiple Configs or partial results,
  use **Open the editor** beside each successful Config on **Update results**.
* Keep the tab open while **Create verified copies** shows progress. With
  **Load it now**, the bot saves the Config and updates rotation first, then loads
  the mission in the background. The editor or results page shows each load's
  status without refreshing your edits. A failed load leaves the copy and saved
  Config in place. Changes made in the editor may need another mission restart.
* A partial batch keeps successful copies. Closing the tab stops later steps.
  If a Config changes after review or fails to save, the batch skips rotation
  and loading on that server. Use **Actions → Update Config** on the new copy
  to review the Config separately.
* Rotation is optional and requires permission to add missions. On each server
  choose **Add to rotation** and optionally **Load it when the server next starts**
  or **Load it now**. Select one copy per server for either or both load options.
  Choose when to load on each populated server at confirmation. Each server
  has its own **Run extensions on the mission** checkbox, on by default. If a copy
  fails, the batch skips rotation and loading on that server. A partial rotation
  can leave entries added, but skips the requested load. The bot's own autoscan
  can still add files independently.

## Upload a Foothold Config file through Discord

Drag and drop a Lua file in a server's admin channel (or the configured `uploads.channel`).
The attachment name must start with `Foothold Config` and end in `.lua` —
`Foothold Config.lua` for the Normal variant and `Foothold Config WW2.lua` for the WW2
variant; release-suffixed names are accepted too. Ordinary `.lua` scripts are left to the
GameMaster plugin.

The target server is resolved first: a channel configured in `uploads.channel` names its server
directly, otherwise the bot asks with the standard **To which server do you want to upload?**
picker. Only after a server is known does the plugin reply publicly to the upload with an
“about to be uploaded” prompt and two uploader-only buttons, **Review uploaded Foothold Config**
and **Cancel**. The prompt carries no Config values or preview and expires after 5 minutes (300
seconds). Nothing is downloaded or written until the uploader presses Review; other members get
an ephemeral refusal. **Cancel** discards the upload before anything is read or written: the
uploader gets an ephemeral “Cancelled, nothing was changed.” notice and both the prompt and the
upload message are deleted. When the prompt expires, the prompt and the upload message are
deleted as well and nothing is written. No direct message is sent.

Pressing the button defers ephemerally, then downloads and validates the file. Validation
errors and the unchanged-Config notice are sent ephemerally; the public prompt and the upload
message are deleted at that point. The Normal or WW2 variant is read from the file content,
not from the name: a Config must carry `FootholdLocale` and exactly one of `Era` (Normal) or
`AllowedWW2Planes` (WW2). Files over 512 KB, binary content, invalid Lua or a Config of the
other variant are refused ephemerally. Uploads are limited to `uploads.discord` roles
(default `DCS Admin`) and can be disabled with `uploads.enabled: false` in
`config/plugins/foothold.yaml`.

The uploaded Config is the new Config: its values, layout and new settings are applied as
uploaded. Settings and list entries that do not exist in the previous Saves Config yet are
marked **NEW** in the web editor. An uploaded release older than the existing Config is
refused. For a valid changed Config, an ephemeral embed preview in the channel shows the server,
Config file and variant, whether the Config will be updated or created, the incoming release
stamp, the actual changed existing values (old → new, each setting on its own line), and the new
settings with their labels, keys and incoming values. Create-from-scratch shows the new Config
without listing its defaults as new. Lists are split across continuation fields when they exceed
one embed field and end with an explicit “... and N more” line only when Discord's embed limits
are reached. The embed footer states that nothing is written until Apply is pressed. Only the
user who uploaded the file can press **Apply** or **Cancel** on that preview; the confirmation
expires after 120 seconds. Apply re-reads the Saves Config before writing, so if the Config
changed while you were reviewing it nothing is overwritten and you are asked to upload the file
again. If the uploaded Config is identical to the existing one, the Config is
not rewritten and no preview is shown. The public upload and button
prompt are removed immediately after the ephemeral confirmation is posted; the ephemeral message
is edited in place to the result of Apply, Cancel or the timeout, and nothing is posted publicly
or sent by direct message. No mission is loaded: the next mission start uses the updated Config,
and mission `.miz` files, the mission list and rotation stay untouched.

When the web admin console is enabled (`frontend: true` in `config/services/webservice.yaml`), the
successful result of Apply carries an **Open in admin console** link button that opens that
server and variant's Foothold editor; the preview before Apply and the unchanged-Config notice
carry no link button (the website still shows the old Config until Apply), and when the console
is disabled no link button is shown.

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
`/foothold update`, or a rotating multi-group `report_layout`. Unchanged cycles read no files
and make no Discord edit; files this plugin writes under `.fhc/fhr_*` are not part of the change
signature. Nodes without `list_files` (older DCSServerBot versions) fall back to reading the
files every cycle. A rotating multi-group `report_layout` disables the metadata change gate for
that server: every cycle refreshes because the table rotation itself is a change.

Slash commands (group `/foothold`):

- `/foothold player` — a player's rank, session and career stats (admins can look up another
  player by name).
- `/foothold podium` — who held a given daily-history position between two dates.
- `/foothold update` — admin: refresh the server's report embed now.
- `/foothold sessions` — admin: the recorded sessions with filters and the pilots' results.
- `/foothold session_close` — admin: end the running session now and start the next one.
- `/foothold session_delete` — admin: delete a finished session from the history.
- `/foothold session_reopen` — admin: make a finished session the running one again.
- `/foothold session_edit` — admin: correct the map or the dates of a session.

## Code map

- `report.py` implements the Foothold report (saves parsing, ranking, embeds, `/foothold` commands).
- `webui.py`, `templates/` and `static/foothold.js` implement the console flow.
- `configdoc.py`, `configrules.py` and `guimetadata.py` handle parsing, edits, rules and fallback choices.
- `configimport.py` merges compatible settings during an instance import.
- `missions.py` discovers mission and Config targets and uses the bot’s Node file operations.
- `missionoptions.py` reads and applies DCS options to reviewed full downloads.
- `releases.py` and `filesupdate.py` read release assets and produce verified mission copies.
- `weaponcatalog.py` fetches and caches weapon suggestions.

## Coming from fh_report

In `config/main.yaml`, under `opt_plugins`, remove `fh_report`, make sure `foothold` is listed once and
restart the bot. Nothing is migrated while `fh_report` is still listed. If
`config/plugins/fh_report.yaml` exists and there is no `foothold.yaml` yet, the plugin creates it once from
your settings and copies the Discord message ids, so the same message keeps being edited. Your original
files are not changed. A `foothold.yaml` you already have is left as it is: add your report settings to
it yourself. Commands change from `/fh_report` to `/foothold`.

## Credits

- Foothold missions and the Config Manager: **Leka** — <https://github.com/leka1986/Lekas-Foothold>
- Original Foothold report plugin, merged into this plugin with the author's permission:
  **Pier_Paolo** — <https://github.com/pierpaolobirdi/fh_report-dcsserverbot-plugin>
