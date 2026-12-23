# Web service — developer notes

The design record of the admin web console: why each mechanism exists and how it is built.

The operator-facing configuration lives in [`README.md`](README.md); this file carries the material
an operator does not need. Most of it also lives in the code comments it summarizes — this file
gathers the parts worth reading together. **No operator rule is defined here**; where a rule is
stated, its source is named.

---

## The write surface

Only three tables carry a write — **servers**, **players** and **nodes**; the last one (instances) is
read-only. The controls appear in **two screens that render the same declaration**: the dashboard's
**Servers** / **Players** / **Nodes** tabs, and the standalone **/fleet** / **/players** / **/nodes**
pages. There is ONE declaration per surface — `SERVER_ACTIONS`, `PLAYER_ACTIONS` and `NODE_ACTIONS` in
`services/webservice/pages/actions.py` — and the route table, the capability map, the page's control
data and the confirm dialog are all readings of it, so a control cannot exist without a declared
capability and a declared action. The **Configuration tab** of a server's own page carries **two more
writes**, declared the same way in the same file: the **DCS config write** (`SERVER_CONFIG_ACTIONS`)
and the **channels write** (`SERVER_CHANNEL_ACTIONS`) — plus the **coalition write**
(`SERVER_COALITION_ACTIONS`, described with the config tab's two below). The same page's **Missions
tab** carries the **mission-list writes** (`MISSION_ACTIONS`, described below), and its **Mods tab**
carries the **mod writes** (`pages/mods.py`, described below). The table below is the WHOLE write
surface — the three tables' rows, the servers page's own *Add server*, the two tabs' writes and the
mods writes.

| Row    | Control              | Capability                  | Action (`__qualname__`) | Confirms |
|--------|----------------------|-----------------------------|-------------------------|----------|
| server | Startup              | `servers.startup`           | `startup_server`        | no       |
| server | Start                | `servers.start`             | `start_server`          | no       |
| server | Pause                | `missions.pause`            | `pause_mission`         | no       |
| server | Unpause              | `missions.unpause`          | `unpause_mission`       | no       |
| server | Restart              | `servers.restart`           | `restart_server`        | **yes**  |
| server | Shutdown             | `servers.shutdown`          | `shutdown_server`       | **yes**  |
| server | Stop                 | `servers.stop`              | `stop_server`           | **yes**  |
| server | Maintenance          | `servers.maintenance`       | `set_maintenance`       | no       |
| server | End maintenance      | `servers.clear_maintenance` | `clear_maintenance`     | no       |
| server | Chat                 | `servers.message`           | `message_server`        | **yes**  |
| server | Popup                | `servers.message`           | `message_server`        | **yes**  |
| server | Delete               | `servers.delete`            | `delete_server`         | **yes**  |
| server (page)  | Add server   | `servers.add`               | `add_server`            | no       |
| player | Kick                 | `players.kick`              | `kick_player`           | **yes**  |
| player | Ban                  | `players.ban`               | `ban_player`            | **yes**  |
| player | Chat                 | `players.message`            | `message_player`        | **yes**  |
| player | Popup                | `players.message`            | `message_player`        | **yes**  |
| player | Mute                 | `players.mute`              | `mute_player`           | no       |
| player | Unmute               | `players.mute`              | `unmute_player`         | no       |
| player | Screenshot           | `players.screenshot`        | `screenshot_player`     | no       |
| player (watch) | Add to watchlist…    | `players.watch`      | `watch_player`          | no       |
| player (watch) | Remove from watchlist | `players.watch`      | `unwatch_player`        | **yes**  |
| player (watch) | Edit the watch reason | `players.watch`      | `edit_watch`            | no       |
| node   | Restart              | `nodes.restart`             | `restart_node`          | **yes**  |
| node   | Shut down            | `nodes.shutdown`            | `shutdown_node`         | **yes**  |
| node   | Upgrade              | `nodes.upgrade`             | `upgrade_node`          | **yes**  |
| node   | Take servers offline | `nodes.offline`             | `take_node_offline`     | **yes**  |
| node   | Bring servers online | `nodes.online`              | `bring_node_online`     | no       |
| node   | Update DCS           | `nodes.dcs_update`          | `update_dcs`            | **yes**  |
| config (tab)   | Save          | `servers.config.dcs`        | `set_server_config`     | no       |
| channels (tab) | Save channels | `servers.config.channels`   | `set_server_channels`   | no       |
| coalitions (tab) | Save coalition passwords | `servers.config.coalitions` | `set_coalition_password` | no |
| mission (tab)  | Add to the rotation  | `missions.add`              | `add_mission`           | no       |
| mission (tab)  | Remove               | `missions.delete`           | `delete_mission`        | **yes**  |
| mission (tab)  | Remove missions      | `missions.delete`           | `delete_missions`       | **yes**  |
| mission (tab)  | Load                 | `missions.load`             | `load_mission`          | no       |
| mission (tab)  | Upload mission       | `missions.upload`           | `upload_mission`        | no       |
| mission (tab)  | Move                 | `missions.reorder`          | `reorder_mission`       | no       |
| mission (tab)  | Set as start         | `missions.activate`         | `set_active_mission`    | no       |
| mods (node)    | Install a mod…       | `mods.manage`               | `install_mod`           | **yes**  |
| mods (node)    | Download…            | `mods.manage`               | `download_mod`          | **yes**  |
| mods (node)    | Change version       | `mods.manage`               | `change_mod_version`    | **yes**  |
| mods (node)    | Remove               | `mods.manage`               | `uninstall_mod`         | **yes**  |
| mods (tab)     | Install a mod…       | `mods.manage`               | `install_mod`           | **yes**  |
| mods (tab)     | Download…            | `mods.manage`               | `download_mod`          | **yes**  |
| mods (tab)     | Change version       | `mods.manage`               | `change_mod_version`    | **yes**  |
| mods (tab)     | Remove               | `mods.manage`               | `uninstall_mod`         | **yes**  |

**The Control column is the declaration's own `label`** — the wording the code gives the
control. Where the screen words one differently, the Missions tab's writes below name both
readings (its bulk removal is declared *Remove missions* and shown on the tab as *Remove
selected…*; its single *Remove* has no on-screen control).

**Two server controls carry a `maintenance` option in their dialog**: *Shutdown* and *Startup* each
carry a `maintenance` **option** — a checkbox with its `off` companion (the `NodeOption` shape the
node row's *Take servers offline* uses), default ON — that mirrors Discord's `/server shutdown|startup`
flag defaults: Shutdown **sets** the maintenance flag, Startup **clears** it. Because the checkbox is a
form field with nowhere else to live, both post to their `<path>/confirm` dialog, where the box is
chosen; *Startup* is the non-destructive half, so its dialog is an **options** form and mints **no**
one-shot token. *Stop* carries **no** option: the process-level stop touches no flag.

**Both launches carry the same two fields**: *Startup* and *Start* each draw the server's **mission
box** (a text field with a `<datalist>` — focus shows the whole rotation with the current name marked,
typing narrows it, and a chip beside it clears the box; the posted value is the mission's logical
name, which the action resolves against a fresh list) and the
**password row** (the Configuration tab's masked field and eye, holding the current DCS password).
*Start* reaches its dialog for those fields alone — it is not a confirmation, and it has no
maintenance box. Both fields are read by the route, not by the action: a picked mission travels as the
action's own `mission` parameter (it moves the rotation pointer before the launch), while the password
is written by the SAME `set_server_config` the Configuration tab calls, **before** the launch and only
when the field differs from what the server holds. A refused password write stops the whole press:
nothing launches. The password row is drawn only where that action exists
(`config_write_available`); who may actually write it is the action's own decision, exactly as it is
for the Configuration tab.

The write roles are `Admin` and `DCS Admin`, and every **server** and **player** row capability above is
declared `scope_grants` — with ONE exception, the creation pair (*Add server* / *Delete*), which carries
the node/instance rule instead (below): a **manager** (an identity whose scope holds a server's
`managed_by`) reaches the rest **on their own servers** and on nobody else's. A `DCS Admin` carries the
same role on both surfaces but the same NARROWED view as Discord: the untagged servers plus the ones
naming one of its roles (`Scope.cluster`), never a server tagged with a role it does not hold. A server
with **no** `managed_by` is **not** a manager's: the scoped source leaves it out of every page, so no
control is built for it, and a crafted POST naming it is refused exactly like a name that does not
exist. The **node** row is another exception and stays so: its six are declared `Admin`-only and
**without** a scope grant (`NODE_ROLES`, `pages/actions.py`), because a manager's scope is a set of
*servers* and taking a whole node — or every server on it — out of service must never widen out of it.
The **mods** pair splits along the same line: `mods.view` (the Mods tab's body and its installed list)
is `Admin` + `DCS Admin` **with** a scope grant, so a hoster reads their own instance's packages,
while `mods.manage` (every mod write, both owners' dialogs, and the node's root-mods page) is
`Admin`-only **without** one: a root package rewrites the game files of every instance on a machine,
and a manager's scope is a set of servers, never a machine. The node row's mods door carries
`mods.manage` for that reason and not `nodes.settings` — an entry point into an editor takes the
capability that owns the resource the editor writes, so the link and the page it opens read the same
predicate and a caller refused the page is never offered its door.

**The Access page (`/access`, `access.view` / `access.write`) edits the WEBSITE's role model without a
code change.** It renders one row per declared capability and one column per role of the bot's role
model (`bot.yaml`'s `roles:` keys plus the built-in names), Admin's column locked and a `managed_by`
column beside the roles, and stores its edits as ONE block of `services/webservice.yaml`
(`DEFAULT.access`, `add` / `remove` / `manager` per capability). The block EXTENDS and NARROWS the
declaration: `permissions.apply_role_overrides` recomputes every effective pair from
`BASE_CAPABILITIES` — the pair the code declared — so a second apply lands the same values instead of
stacking, and the code keeps declaring the shipped behaviour. `Admin` cannot be removed, this page's
own pair is structural, and a `managed_by` grant exists only where a server can be named
(`permissions.MANAGER_SCOPE_NEVER`). A save is live on the next request (the gate, the sidebar and the
tab strips all read `permissions.allows`, which reads the table per call).

**The block is applied to ONE process, at install and on every save.** `install_shell` restores every
declared capability to its base (`permissions.reset_to_declared_bases`) before the pages declare and
then applies the stored block after they have — a rebuilt application (`WebService.stop()`/`start()`,
the master/agent switch) must start from the DECLARATIONS, or its re-declaration of a base meets the
previous install's applied override and `declare_capability` refuses it. Two consequences worth
knowing before adding a capability: a capability a plugin declares **after** `install_shell` in the
same process (a plugin that registers once the bot is ready) keeps its fresh declaration until the
next install — no hook re-applies the block to a late declaration — and a capability that is applied
then re-declared is idempotent only because of that restore, never because `declare_capability`
tolerates a second pair. A `DEFAULT.access` block that is malformed (not a mapping, an entry that is
not a mapping, an unknown key inside one, a value it cannot read) is applied as far as it can be read
and each skipped key is logged at ERROR and listed on the page: unknown NAMES were always refused
loudly, and unknown SHAPES are now refused the same way.

It decides the website ONLY: the bot's commands keep their own decorators (`core/utils/discord.py`
reads `bot.roles`, never the capability table), so a role narrowed here can still act in Discord.

**Update DCS is ONE control for three words** — update, roll back, switch the branch — because the
engine has one call for them: `Node.dcs_update(branch=…, version=…)`
(`plugins/admin/actions.py`'s `update_dcs`). The dialog therefore asks *which branch* and *which
version* (plus the players' warning time and whether the node announces the result), and the action
resolves whatever it is not told exactly as `/dcs update` does: no branch is the INSTALLED one, no
version is the newest build on the chosen branch. It is **offered always** on a node that declares a
DCS installation — no state gate and no availability check — because a rollback happens precisely when
nothing is "available", so a check-gated control would withdraw itself at the one moment it is needed.
The only condition is the configuration fact `needs_dcs` (the node's `DCS:` block in `nodes.yaml`),
read from the source with no node call.

Its two picks come from two different places, and neither is a page render asking a node: the BRANCH
list is `/dcs update`'s own rule applied to configuration and the CACHED DCS check
(`dcs_branch_values` — `release`, plus `testing`/`nightly` only for a node with DCS credentials, all
three `dcs_server.`-prefixed for a `dcs_server`-family installation), and the VERSION list is read **on
demand** from `GET /nodes/{node}/dcs/versions?branch=…` (`nodes.dcs_update`'s own capability), which
answers `{"versions": [...]}` newest first or `{"versions": [], "reason": "<one sentence>"}` — never a
500 and never an invented entry. The branch query is VALIDATED against the same allow-list the picker
offers, so a free-text branch is never forwarded to the node, and the node's name travels as ONE
percent-encoded path segment (`dcs_versions_path`). The dialog is `templates/dcs_update.html`: the
shared `confirm.html` plus the one script that fills that pick.

The Configuration tab's three writes do **not** follow the server/player row rule, and their own
roles/scope rules differ from each other (`NODE_ROLES` is `Admin` alone, `declare()` in
`pages/actions.py`). All three are `POST` forms — the DCS Save to `/actions/server/config`, the
channels Save to `/actions/server/channels`, the coalition Save to `/actions/server/coalitions` — with
the target and the CSRF token in the body like every other write; none confirms and none has a dialog.
The DCS Save is offered only on a server that is down (`SHUTDOWN`/`STOPPED`/`UNREGISTERED`), the
channels Save in every state (a channel change applies immediately, no restart), and the coalition
Save in every state but `LOADING`/`SHUTTING_DOWN`/`UNREGISTERED` (`RUNNING`/`PAUSED` here — the bot's
own method tells DCS live):

* the **DCS config write**, `servers.config.dcs`, is declared `Admin`-only **with** a scope grant: an
  Admin changes everything, and a **manager** may change every setting of a *server in their scope*
  **except** the keys the manager deny-list names (`core/server_config`) — today the server **port**
  (`port`). The deny-list is enforced in the action, not only at the page: a manager's crafted POST of
  a denied key is refused with a typed sentence and nothing is written. A `DCS Admin` is refused here:
  `allows` is satisfied by the `Admin` role or by a managing scope, and a `DCS Admin`'s scope is the
  cluster role's own (`Scope.cluster`) — a ROLE's scope, which `manages_any_server` never counts as a
  managing one, so it is neither.
* the **channels write**, `servers.config.channels`, is declared `Admin`-only **without** a scope grant:
  a manager may not write the channels **at all**. The channels are also named in the same manager
  deny-list (`CHANNELS_ITEM`, `core/server_config`), so the whole channels card is omitted from a
  manager's view and the action re-checks a direct caller.
* the **coalition write**, `servers.config.coalitions`, is declared `Admin`-only **with** a scope grant
  (the DCS write's rule: a manager reaches the coalition passwords of a server in their scope). It
  writes the blue/red join passwords through the bot's own `Server.setCoalitionPassword` — never the
  hash, never the file. The cleartext is read back from the `servers` table by the READ action
  `get_server_coalitions` (through `core.actions.read_action`, the *unguarded* twin — a render must
  read while a power action runs). Unlike the DCS/channels faces, both actions **refuse** the REST/MCP
  transports (`_coalition_authorised`): a coalition password has no REST consumer, and an API key must
  not become a fleet-wide cleartext reader.

**The Missions tab's writes.** A server's own page carries a **Missions tab** whose writes are declared
in the same file and the same way — `MISSION_ACTIONS` (`pages/actions.py`) — but, unlike the row
strips, they are a tab's controls, not `SERVER_ACTIONS` rows. Each is one `POST` to its own route with
the target and the CSRF token in the body, and none is in the node row's `Admin`-only set: the mission
writes follow the server rows' `scope_grants` rule, so a **manager** reaches them on their own servers.

* **add**, `POST /actions/server/missions/add` (`missions.add`, `add_mission`) — puts a mission that is
  already on the server into its rotation list; reached through its options dialog (the mission picker
  and the *Load it now* / *Load it when the server next starts* choices), and it confirms nothing,
  because adding is not destructive. Accepted in **every** state.
* **remove**, `POST /actions/server/missions/delete` (`missions.delete`, `delete_mission`) — takes ONE
  mission out of the rotation list, optionally deleting its file from disk; confirms through its dialog.
  Accepted in **every** state. It has **no on-screen control**: the Missions tab's removal is the
  bar's bulk action below, so only the declaration, its route and its `<path>/confirm` dialog
  remain — nothing the tab renders reaches it.
* **bulk remove**, `POST /actions/server/missions/delete_bulk` (`missions.delete`, `delete_missions`)
  — the single remove above, repeated over every selected mission in ONE write; its dialog carries the
  per-mission checkboxes that ARE its selection. It **refuses exactly `LOADING`** — every other state
  sticks — because in `LOADING` the process is up but the bot's `deleteMission` would edit the file and
  the change is reverted. It is **declared *Remove missions* and shown on the tab as *Remove
  selected…*** — the bar's button carries its own wording (which the follower script rewrites to
  *Remove N missions…* once it takes over), while the dialog's own button reads *Remove missions*.
* **upload**, `POST /actions/server/missions/upload` (`missions.upload`, `upload_mission`) — sends a
  `.miz` file from the operator's own computer into the server's missions directory and adds it.
  It **refuses `LOADING` and `SHUTTING_DOWN`** — every other state accepts — because DCS writes
  `serverSettings.lua` itself in both of those windows, so an upload that adds a mission to the
  rotation races its own copy of that file. In those two states the Missions tab omits the control
  and states the refusal where it would have been.
* **load**, `POST /actions/server/missions/load` (`missions.load`, `load_mission`) — starts the chosen
  mission now; offered only in `RUNNING` / `PAUSED` / `STOPPED`.
* **set the start mission**, `POST /actions/server/missions/activate` (`missions.activate`,
  `set_active_mission`) — makes a configured mission the START mission through the bot's own
  `setStartIndex` (never a hand-written settings write). Its control is the selection bar's
  *Set as start* button, not a per-row one: it acts on the ONE ticked row. It **refuses exactly
  `LOADING`** — every other state sticks — the same narrower gate as bulk removal, and for the same
  reason.
* **move**, `POST /actions/server/missions/reorder` (`missions.reorder`, `reorder_mission`) — reorders
  ONE mission in the rotation list. The declaration is ONE `Move` control, which the row renders as
  two glyph buttons (up and down — each absent at the end where a move would be a no-op); there is no
  named *Move up* / *Move down* pair. It is **process-down only** — `UNREGISTERED` / `SHUTDOWN` /
  `SHUTTING_DOWN` — because a reorder made while DCS is up is reverted.

**The Mods writes.** Mods are packages in one of two folders, and which folder is the OWNER, not a
second page module: `RootFolder` is a node's DCS installation (shared by every instance on that
machine) and `SavedGames` is one server's. So the node page (`GET /nodes/{node}/mods`, root half) and
a server page's **Mods tab** (`SavedGames`) render ONE body, and every write lives at
`POST /mods/{owner}/{target}/{verb}` — `install`, `download`, `change`, `remove` — with the target's
own dialog at the same path and the write at `<path>/run`.

* **Every one of them confirms**, and none uses `confirm.html`'s `<path>/confirm` shape: the DIALOG is
  the verb's own page (the package pick, the two download fields, the version list, or the shared
  removal confirmation), it **mints** the one-shot token for that target and verb, and `<path>/run`
  **consumes** it — a POST that did not come through the dialog is refused with the console's 403 and
  nothing reaches the service. That is why all eight rows above read **yes**.
* **The gate has two halves.** The page states whether a write is possible right now — every server on
  the node down for `RootFolder`, that one server down for `SavedGames` — read from the console's own
  in-process state, never by asking a node; a closed gate removes the two doors, every row control and
  the whole Actions column, and the card's chip reads `read-only`. The SERVICE re-checks it, and a
  server that starts between the render and the POST is refused there with its own sentence.
* **The installed list is a database read** (`list_installed_mods`), so the page renders while a node is
  offline and asks no machine anything. The package FOLDER is a node read and happens only when a
  dialog is requested, because its path carries variables only the node owning the disk can expand.
* **The node row's door takes `mods.manage`**, not `nodes.settings`: the node page owns mod management on
  that machine. The main menu is unchanged — neither surface is a place of its own on it.

**Two things that look like one.** The server row's *Maintenance* / *End maintenance* is the
MAINTENANCE FLAG (`servers.maintenance`, a persisted switch that keeps a server out of service and is
the scheduler's to honour — the same operation as Discord's `/scheduler maintenance|clear`), and the
node row's *Take servers offline* / *Bring servers online* is POWER: it stops the servers that are up
and starts the ones it stopped. They are independent — a node can be powered off with every flag
clear, and a server can be flagged while it is running — and the words never cross: "offline" means
the SERVERS, never the node's own process, which is *Shut down* (`MAINTENANCE.md`).

**How a control is decided.** A control is built only when *all* of these are true, each read from the
one place that decides it:

* **capability** — `permissions.allows` (`services/webservice/permissions.py:146`), the same predicate
  the route's capability gate runs (`:699`), so "offered ⊆ authorised" holds by construction;
* **scope** — the row comes from the *scoped* source every page renders from, so a server (or a
  player's server) outside the caller's scope is not in the source at all and no control is built;
* **action availability** — `action_available(qualname)`, so an installation whose `mission` plugin is
  not loaded offers no button that could only answer a refusal (see
  [`core/ACTIONS.md`](../../core/ACTIONS.md#8-deployment-and-the-two-silent-failures));
* **the row's state** — `statuses` on a server control (Startup only on `SHUTDOWN`, Pause only on
  `RUNNING`, …; **empty means every state**, which is what the maintenance flag pair declares, since a
  flag is not a power state), `when_muted` on the mute pair and `when_maintenance` on the flag pair
  (so exactly one half of each pair is drawn), and `states` on a node control — where the power pair's
  gate is the node's OWN state (`node_power_states`: is it heartbeating and carrying servers? is a
  power-off on record?), never the servers' statuses and never the maintenance flag it no longer
  manipulates.

**An unusable control is ABSENT, never rendered disabled.** When no row of a table offers a control,
the Actions column is not rendered at all — no header, no empty cell — and the table's chip reads
`read-only` instead of `actions` (`services/webservice/templates/_table.html:44`). A `read-only` chip
therefore means *the console found no action to offer*, **not** "you are not allowed" — see the
empty-registry trap in `core/ACTIONS.md`.

**Every WRITE is a POST form** carrying the session's CSRF token and the **target in the body** —
never a state-changing GET, and never a target in a URL, so an action cannot be pointed at another
server or another player by editing a link (see the action layer's seam, `core/ACTIONS.md` §3). The
one control that is not a write is the node row's *Download log* (below): a **GET** link with its
target in the URL, because that is what a download is — and it is a READ, so there is nothing for a
CSRF token to protect.

---

## The node row's log download

The node row carries ONE **read** control beside its write strip: *Download log*. It hands over THAT
node's own bot log file — agent and master alike — as a file download, on demand. It is a route
(`GET /nodes/{node}/log`, `pages/nodes.py`), never a render step, so the console's no-RPC-on-render
rule is intact: rendering a page asks no node for anything.

* **The gate is the log PANEL's own capability** — `logs.view` (`Admin` only, no scope grant),
  named through `pages/logs` as `LOG_DOWNLOAD_CAPABILITY` rather than re-spelled. No new capability
  exists; a caller who is not offered the control meets the SAME 403 the `/logs` panel answers with.
* **The path is resolved ON THE NODE.** The console sends the RELATIVE `logs/dcssb-<node>.log` — the
  very path `run.py:91` writes the node's own rotating log at — to `Node.read_file`, which resolves
  it in the working directory of the node that answers (the master for its own row, the agent's own
  process for an agent's row). A master-local absolute path would be wrong on any other machine
  (this project runs on WSL and Windows), so none is ever built; `plugins/admin/commands.py:514`
  reads a node-side file the same relative way.
* **The payload is bounded.** A log AT OR BELOW `LOG_DOWNLOAD_MAX_BYTES` (10 MiB — `run.py`'s own
  default `logrotate_size`) is served WHOLE; a log ABOVE it is **refused** with its own sentence and
  served not at all — never a truncated file that downloads like a complete one. The bytes are read
  before the check because `read_file` is a whole-file contract, so the limit bounds what the console
  HANDS BACK, and the ruling is stated on the constant.
* **Every failure is its own sentence**, in plain text (never a zero-byte download that looks like an
  empty log): the node is offline or unknown (404), there is no log file yet (404), the node cannot
  read its own file (403), it does not answer in time (504), it answers with a failure CODE instead
  of bytes (502 — `read_file` is `bytes | int` and an `int` is never content), or the log is above
  the limit (413).
* **What it does NOT do:** it does not tail, stream, merge or live-update an agent's log. The console's
  log PANEL stays master-only; a node's log is here only ever ONE complete file somebody asked for.

---

## The node log viewer

The node row carries a SECOND **read** control beside *Download log*: *View log*. It tails THAT
node's OWN bot log — agent and master alike — on the website, the way the per-server **Log** tab
tails a server's `dcs.log`. The request: *"a similar solution for the node logfiles as for the
servers logfiles so that we can look at logfiles of remote nodes on the website."*

* **The mechanism is already built.** `Node.read_file_window` (`core/data/impl/nodeimpl.py`) is a
  windowed, bounded read that works against agents: on the master it `seek`s its own disk, on an
  agent it writes ONLY the window into the one-shot `files` drop-box row and the master
  reads-and-deletes it. **No protocol change, no new table or column, no new disk.** The viewer is
  the machine's SECOND consumer (the server Log tab was the first).
* **The routes** are `GET /nodes/{node}/log/view` (a page) and `GET /nodes/{node}/log/window`
  (JSON: `?offset=` to follow, `?behind=` to page back), both in `pages/nodes.py`. The page renders
  the SAME card the server Log tab renders — 40 lines / 64 KiB windows / 3 s follow / "Load older"
  — and is driven by the SAME follower script (`static/server-log.js`): the card carries the same
  `id="dcs-log-card"` and `data-*` attributes, so the two viewers share one implementation. The
  only differences: the log is the node's own `logs/dcssb-<node>.log` (read through
  `Node.read_file_window`), there is no level filter and no artifact picker.
* **The gate is the log PANEL's own capability** — `logs.view` (`Admin` only, no scope grant) —
  the SAME one the log download declares. No new capability exists; the two read controls are
  offered to EXACTLY the same caller, and a crafted request meets the same 403.
* **Every failure is its own sentence**, never an empty viewer: the node is offline/unknown; no log
  file yet (the NORMAL `pending` state — the follower keeps its cadence and the sentence becomes the
  log the moment the file appears); the log was rotated AWAY (the same `pending` answer, never a
  stale tail); the node cannot read its own file; it does not answer in time; it answers a failure
  CODE instead of bytes; and a rotation that lands mid-stream or mid-walk (the view RESETS and says
  so — two files are never spliced). The offline/unknown sentence is the server Log tab's own; the
  other five name the NODE's own log.
* **The list page mirrors the Servers page.** The Nodes table's columns are **Node** (with a
  `master` tag), **State** (a dot + ONLINE/OFFLINE word — a real, sortable, in-process fact), and
  the **Instances** / **Servers** / **Players** counters. Two facts are deliberately NOT columns: a
  per-node bot **VERSION** (the bot version is cluster-wide, so a per-row cell would imply a fact
  the row does not have) and **Last seen** (it lives in the database, which the pure, in-process
  read model does not read — a wrong figure is worse than none). See `_table.html`'s node row.

---

## How a write is submitted (the background path)

**A control submits in the background — the strip AND the dialog.** Every write is submitted with
`fetch` by the console's ONE interceptor (`services/webservice/static/submit.js`, loaded by
`base.html` on every page) and the page is handed over to a fresh render ONCE THE WRITE HAS ANSWERED,
so a plain form POST no longer holds the browser while the action runs and the row can show that
something is running. The wait itself is visible: the pressed control wears the console's `busy` idiom
until the answer lands, and a second press while the write is pending is ignored (one request per
press, nothing retried). A control that opens a **dialog** (a confirmation, or Startup's options form)
is itself a plain form — its answer IS the dialog page — but the dialog's OWN action form takes the
background path too, and it hands the page back ONCE THE WRITE HAS ANSWERED. Firing the POST and
leaving alongside it raced the render, so a DELETE that took a moment came back with the removed row
still listed; the fix is that `submit.js` navigates only once the write has answered. A refusal is no
longer shown in a line of the dialog's own: it rides the one-shot notice like every other write's
outcome.

That shows as TWO signals, with two scopes:

* **the pulse, on the control you pressed** — a control is `busy` (`aria-busy` + the animating class)
  while a write **through that control** has been issued and **the observable that action moves** has
  not reached the state its action **settles** at. The expectation record names the submitted action's
  key, the observable it watches and the action's `settled` states
  (`pages/actions.remember_awaiting_change`), so pressing *Maintenance* pulses *Maintenance* and
  leaves *Startup* alone, and vice versa. For every power action the observable is the row's status,
  and the pulse ends only at the action's INTENDED end state — `RUNNING`/`PAUSED` for a
  startup/start/restart, `SHUTDOWN`/`STOPPED` for a shutdown/stop — NOT at "the status moved". A real
  DCS boot reads `LOADING` for most of the minute it takes (a state no control is gated on), and the
  old "any change" rule spent the pulse one or two seconds in, so it was gone before anyone saw it;
  `LOADING` (and a shutdown's `SHUTTING_DOWN`) never ends it. A `restart` is submitted IN a settled
  state (`RUNNING`), so the read also requires the row to have LEFT that state first (the `departed`
  latch), which is what stops it re-arming. The flag pair watches the `server.maintenance` flag instead
  (a flag is not a power state: pressing the flag pair moves no status at all, and it lands before the
  response returns, so its expectation is spent on the next render rather than pulsing to the ceiling).
  It is bounded to `AWAIT_CHANGE_SECONDS`, so a start that never comes up cannot pulse forever; a
  failed or refused write drops the expectation at once, and a spent expectation is dropped the moment
  it is read (so it can never re-arm).
  A CONTROL WHOSE OPERATION IS PENDING STAYS ON THE ROW: while the row is transitional
  (`LOADING`/`SHUTTING_DOWN`) and a start/restart is pending, `server_controls` renders that pending
  control's own glyph — `busy` and `DISABLED`, a statement rather than an invitation — where the row
  would otherwise render NOTHING (there is no control gated on `LOADING`). That is what gives the
  pulse a glyph to run on through the boot.
  IT IS PROCESS-SIDE AND KEYED BY TARGET, held by `pages/actions` exactly like the seam's
  in-flight set — NOT in the session, whose cookie the route writes only on its reply. It is read ONLY
  for a row the caller is already rendering (never listed, never counted), so it can say nothing about
  a server the caller cannot see.
* **the row marker, on the row** — the action seam's in-flight set says an action is running on this
  target right now (`core.actions.in_flight_targets`), but it keys the TARGET and cannot say WHICH
  one, so it is rendered as a class on the row's strip container (`busy` + `data-busy`) and **never
  on a glyph**. Stamping it on every control of the row is what made the wrong glyph blink; the fact
  belongs to the row, where it is honest, and the marker carries no animation.

The request is the form's own, unchanged; `keepalive` lets it outlive the navigation, and the action
seam does not cancel an abandoned handler.

The write's OUTCOME (a success, or a refusal) is carried back to the person by the **live path**:
`services/webservice/pages/live.py` renders the one-shot notice as a fragment target (`notice`),
delivered by the polling fallback on its next poll and by the stream's snapshot for an outcome that
is already stored when the stream connects (a refused write is decided in milliseconds, so the fresh
render's stream sees it) — so a refusal is seen without a reload. This holds for EVERY write, the
dialog's included, and for the refusals the ROUTE itself makes (no signed-in identity, a spent/absent
confirm token, an out-of-scope target — `pages/actions._refusal_notice`), which used to be
a bare 403 nobody read. With JavaScript off every form is a plain POST, exactly as before.

---

## The confirm rule, and the two server-side tokens

**The confirm rule.** A control that DECLARES `confirm` — the `WriteAction.confirm`,
`PlayerAction.confirm` or `NodeAction.confirm` flag, which is what the table's **Confirms** column
reads — does not POST its action: it POSTs to `<path>/confirm`, which renders the dialog
(`services/webservice/templates/confirm.html`), and the dialog's form carries a **one-shot confirm
token** minted for that target. It is not only the power writes: the declarations that carry it are
the server row's *Restart*, *Shutdown*, *Stop*, *Delete* and its *Chat*/*Popup* pair; the player
row's *Kick*, *Ban* and its *Chat*/*Popup* pair; the node row's *Restart*, *Shut down*, *Upgrade*
and *Take servers offline*; the Missions tab's *Remove* and *Remove missions*; and every mod write,
whose dialog is the verb's own page instead of `<path>/confirm` (see the Mods writes above). *Bring
servers online* is the node row's one half that does NOT confirm — ending the maintenance IS the
operation.
The table's **Confirms** column and `capabilities` (which registers each confirming control's dialog
route from the same flag) are the readings of that set, and
`tests/test_webui_developer_controls.py` keeps the column equal to the declarations — so the column,
not this sentence, is where the set is checked. The action's own route
**refuses a POST that did not come through the dialog** (`services/webservice/pages/actions.py:4643`):
a confirmation a `curl` can skip is decoration, so the check is server-side. The dialog's wording
names the **real consequence** in the user's terms — the players currently flying on a restart, the
count on a shutdown — assembled from the **resolved** object, never from a field the browser sent.
`WriteAction.dialog` is what decides "posts to a dialog": an action that **confirms** *or* **carries an
option** does; only `confirm` mints the token.

**EVERY node control posts to its dialog's path**, and the token is what differs: the lifecycle trio
and *Take servers offline* are confirm-required (`action.confirm`), so their own routes demand the
one-shot token; *Bring servers online* has **no option and no token** — its dialog is a one-button
form that runs the operation directly, because bringing the servers back *is* the operation. On the
**server** row it is the same shape for *Shutdown* (confirms, and carries the flag box) and *Startup*
(the box only, no token): the option's `field` is the ACTION's own parameter name, parsed from the body
and handed to `call_action`, with the `off` companion saying "off" for a cleared box.

The **maintenance flag pair** on the server row confirms nothing either: it is a reversible state
change, so both halves submit directly and have no dialog at all (the same rule the mute pair
follows).

**A NODE power action pulses the SERVER rows it moves**. *Take servers offline* and *Bring
servers online* start or stop their servers INSIDE the bot's action, so no per-server write is
submitted from the browser and their rows would carry no expectation — the node row would behave and
the server rows would not. After such a write is **accepted**, `pages/actions.node_moved_names` seeds
the SAME expectation store on the servers the operation WILL move, describing each through the
SERVER_ACTIONS record (`shutdown` for *offline*, `startup` for *online*), so their rows pulse on the
servers page and the dashboard and END by the identical rules (settled state / failure / ceiling). The
servers are enumerated from the caller's own **scoped** source, matched on the node's name, so an
expectation is only ever seeded on a row the caller already sees (the non-disclosure rule, unchanged).
The set is a **prediction**: *offline* names the in-service servers (not `SHUTDOWN`/`UNREGISTERED`;
the engine's own `in_service` test), *online* names the servers the power-off RECORD stopped — read
BEFORE the action runs, because the action clears the record as it reverts it — or, with no record,
the servers that are down and unflagged; a server already in the settled state is not seeded, a
refused or failed write seeds nothing, and a second node action replaces (never stacks) an entry.

**The two server-side tokens that make a confirm real:**

* the **one-shot confirm token** — minted per dialog render, keyed on the action path and the resolved
  target, held in the session (bounded to 8 pending), compared in constant time and **spent on use**,
  so a replayed dialog form is refused rather than re-running the action
  (`mint_confirm_token` `:2633`, `consume_confirm_token` `:2654`);
* the **CSRF token** — one token per session, rendered into every control's form as `_csrf_token`
  (`services/webservice/session.py:52`) and re-checked by the route's `csrf_protect` dependency
  (`:307`). It is accepted, not spent, and there is **no CSRF middleware**: a blanket "unsafe method
  needs a token" check would refuse the RestAPI plugin's Bearer-token POSTs, which carry no cookie and
  no CSRF token.

The layer that a control ultimately reaches — the registry, `@action`, the `ActionContext`
constructors, `resolve_scoped_server`, `call_action` and the audit — is documented in
[`core/ACTIONS.md`](../../core/ACTIONS.md).

---

## Member resolution, and the Server Members Intent

discord.py only caches guild members when the bot has the **Server Members Intent**. With
`privileged_intents: false` in `config/services/bot.yaml` — what this repo itself recommends for
guilds over 10.000 members — that cache is **empty for everyone**, the guild owner included, so the
console resolves the member itself instead of concluding that nobody is a member:

1. **Intents ON** (`privileged_intents: true`): the bot's **live member list** is used, exactly like
   the rest of the bot. A role change is effective on the very next request, and no extra Discord
   call happens.
2. **Intents OFF**: the login asks Discord for that ONE member (`Guild.fetch_member`, a single-member
   REST call — the *bulk* member list is what needs the intent), falling back to asking **as the
   user** (`GET /users/@me/guilds/<id>/member`, which is why the flow requests the
   `guilds.members.read` scope alongside `identify`). The per-request path then answers from a short
   in-memory cache (`auth.discord.member_ttl`, default **60 s**, clamped to 1..3600) and refreshes it
   in the background as soon as an entry is used after its TTL; a request never fails just because
   the entry aged out. A subject with **no** entry is refused while the refresh runs, and a refresh
   that **fails** drops the entry, so a stale answer is never kept alive by a failure.
   **Trade-off, stated plainly:** with the intent ON a removed member or role is effective
   immediately; with it OFF that takes effect within `member_ttl` plus one refresh — never at cookie
   expiry, and never at all while Discord is unreachable.

Each login logs **which path resolved the member** (`the bot member cache`, `the bot REST lookup` or
`the user-side members.read lookup`), so an operator can see what their intents setting exercises. A
lookup that fails never becomes a 500 and never becomes an open door: the login is refused and the
failure is logged.

> **Deliberate divergence from the bot's own behaviour.** The bot's player auto-matching *declines*
> when there is no member list (`services/bot/dcsserverbot.py:664`). The console must not copy that —
> refusing on an empty cache would lock the operator out of the admin UI — so this path degrades
> (one REST lookup per login, at most one refresh per `member_ttl`) instead of refusing. The
> corollary: **"is not a member of the bot's guild" is only ever logged when the bot can actually
> see members.** Without the intent the refusal names the intent/cache problem and the way out.

---

## The retryable refusal (the page a restarted bot serves)

The gate answers an identity it cannot verify *yet* with `RETRYABLE_STATUS` (503) plus a `Retry-After`
header (`permissions.mark_identity_unverifiable`). Every non-browser caller keeps the JSON body it has
always had; a browser gets `shell.retryable_page` — a standalone page that says the console has just
started and is verifying identities, and re-requests the SAME path (plus its query string) on its own,
bounded to `RETRYABLE_PAGE_MAX_ATTEMPTS` (10) and `RETRYABLE_PAGE_BUDGET_S` (60), then stops and offers
a manual retry. It is never a redirect to the login door: the visitor is signed in, only the
verification is late. This is what turns a bot restart into a short automatic pause instead of a
manual reload. Its copy (HTML and its own JS status lines) is composed in Python and translated at
render through the request's per-language environment. See `services/webservice/shell.py:501`.

---

## The action layer

Documented in [`core/ACTIONS.md`](../../core/ACTIONS.md): the registry, `@action`, the
`ActionContext` constructors, `resolve_scoped_server`, `call_action`, the in-flight set and the audit.

---

## The schema-driven config page (Settings)

`GET /settings` is not hand-written: it is GENERATED from a pykwalify schema
(`services/webservice/configgen.py`), and its save goes through the ONE config-write primitive
(`core/utils/configwrite.patch_config_file`). The first consumer is the install's
`main.yaml` against `schemas/main_schema.yaml`; the page is the pattern every later config page copies.

**The mapping** (schema construct -> control), exhaustive: `bool` -> switch; `int`/`float` (+ `range`)
-> number; `str` -> text; `text` -> textarea; `url` -> text; `enum` -> select; `seq` of scalars ->
row list; `seq` of maps -> row list of sub-forms; `map` -> fieldset; `include:` -> resolved
transitively (the bot's OWN file set, `configgen.schema_files_for`) AND made visible: a partial
declared in ANOTHER file (`commands_schema` out of `schemas/commands_schema.yaml`, a plugin's ballot
siblings, a node's `extensions/**`) renders as its own fieldset marked with that file, and an include
cycle is stopped by the guard and shown as a sentence, never expanded;
`regex;(.+)` key -> "Add entry" (free-text key + the rendered sub-form); `type: any` + `enum` of
includes -> layout chooser (List/Single); `func:` -> the control is flagged **validate on save** (and
an unresolved/`any` leaf is too — the schema is the last word on it);
`default:` -> prefilled; `nullable: false`/`required: true` -> marked required.

**Sections (optional).** On a scoped page (a plugin, a service, an extension) a rule's `name:` is the title
of the collapsible section the field is drawn in: `podium_days: {type: int, name: 'Podium', desc: '…'}`.
Fields with the same `name:` share a section, in order of first appearance, and each section has its own
`+ Add`. Fields without one come first; a schema that uses none keeps the flat list. `name:` is a pykwalify
keyword that validates nothing, so it changes neither the config file nor its validation. Titles are
translated with the descriptions (`schema_i18n`). `class: 'index'` on the map that holds the fields adds an
index of its sections beside them. `plugins/foothold/schemas/foothold_schema.yaml` is an example.

**What the schemas carry, and what they do not.** The schemas hold IDENTIFIERS, not prose — a field's
label is its schema KEY, printed verbatim and left English in every language (translating a key would
break the link between the page and the file it writes). The generator's own chrome words
(`configgen.KIND_LABELS`, the default/required/validate-on-save markers, the restart banner) are
`i18n._`-marked and filled in every catalog. **Do not translate a key.**

**The save.** The form posts `f.<dotted path>` fields (a bool is a checkbox + a companion hidden
field; a scalar list repeats its name). The route reads them back through the SAME generator tree
(`configgen.apply_form`), mutates the round-trip document in place, and hands it to
`patch_config_file` with the rendered revision (a stale form is refused) and `schemas` =
`configgen.schema_files_for(<the file's schema>)` — for `main.yaml` that is `main_schema.yaml` alone,
for a plugin config it is the plugin's own schema files PLUS `schemas/commands_schema.yaml`, so a save
over an INCLUDED block is not refused for a missing partial. **An `include:` is a SCHEMA partial, not
a value reference: the included block's VALUES live in the file being edited, so an edit inside it is
written into the INCLUDING config file — never into the schema that describes it.** The page says so
beside each included fieldset (the `included: <file>` badge and the sentence that a save writes here,
never into `<file>`). Only a GENUINE change is written — an untouched field is skipped before the
primitive's no-op rule, and a key the file does not carry yet is not created by merely showing it — so
a save touches only the line the operator moved, comments and formatting intact. There is NO second
write path: the page never opens or writes a file itself.

**Honesty.** Configuration is read once at startup, so a save changes nothing in memory: the banner
reads `configgen`/settings' `SAVED_RESTART` — *"Saved — this configuration applies on the next bot
restart."* — and the page never pretends otherwise.

**Capability.** `settings.view` and `settings.write`, both `("Admin",)` with NO manager scope grant
(the install's own configuration is not a server a manager's scope could name). Declared through the
console's own pipeline and gated by the registrar like every other route.

**What the mapping cannot express** (rendered, but not fully two-way from the form): a sequence of
maps is edited per-row by index (add/remove renumber through `static/configgen.js`); a regex entry's
KEY is free text and a rename is not a typed operation; a `type: any` layout chooser renders BOTH
shapes and the server picks the one whose fields were posted. Anything the generator cannot give a
faithful widget falls back to an editable value flagged **validate on save**, and the schema
validation on the write is the final word.

---

## The public site

The site surface is the console's separate, unauthenticated face: one route tree per site in the
`webservice.yaml` `sites:` block, registered under the owner `site` with an EMPTY prefix
(`site_pages.register`), so the console's mount never moves a site path. Every route below is
declared `public` (`permissions.PUBLIC`): no session, no capability and no scope — an anonymous
visitor and a signed-in member read the same page, and the only per-identity difference is the
shell's chip and the figures of `/me`.

`<site>` in the table is the site's own prefix: `""` for the root site and `/<slug>` for a group
site, so `/rankings` is the root site's leaderboard page and `/group1/rankings` the same page of
`group1`. Every path is built by `site_pages.site_url`; no page module spells a site root.

No site path may be one the legacy REST API claims: `plugins/restapi` registers its surface at its
configured `prefix:`, which defaults to `""` (the site root), and a peer's normal route WINS a shared
path over a site page's low-priority route. The addresses in `site_pages.NAV_PATHS` therefore stay off
that surface — the leaderboard page is at `/rankings`, not at the API's `/leaderboard` — and
`tests/test_webui_site_public_route.py` compares every declared address with the plugin's own route
list, so a page added on an API path fails instead of answering the API's refusal.

| Page | Route | Capability | Read |
|------|-------|------------|------|
| Overview | `GET <site>/` | `public` | `community_totals`, `activity_over_time`, `server_board`, `leaderboard` (playtime / all) and `squadrons` (`services/webservice/site_reads.py`), all bounded to the site's servers |
| Leaderboard | `GET <site>/rankings` | `public` | `leaderboard` (metric, period, offset, sort column and sort direction from the query string; the column and direction are whitelisted in the read) |
| Servers | `GET <site>/fleet` | `public` | `server_list` (the live roster plus `mv_serverstats`' all-time figures, bounded to the site's servers) |
| Squadrons | `GET <site>/squads` | `public` | `squadrons`, once: the stored layout (`cards` or `list`) draws it, and the list's `?by=` / `?server=` narrow that same answer through the site context |
| One squadron | `GET <site>/squads/{id}` | `public` | `squadron_detail` (the `squadrons` row for the `squadrons.id` primary key, its roster and its credit split, each figure bounded to the site's servers); an id this site does not carry answers its not-found page |
| Fleet live cells | `GET <site>/fleet.json` | `public` | `fleet_live` (the roster half alone: state, players, mission, clocks — no statement and no RPC, so the page polls it). `?server=<name>` narrows it to one server of the site and adds its cached live read's state, which is what that server's own page polls |
| One server | `GET <site>/fleet/{name}` | `public` | `server_detail` (built on `server_list`), plus the cached live read (`live_read`) for the weather and extension blocks |
| Pilot search | `GET <site>/players` | `public` | `pilot_search` (query, offset from the query string) |
| Pilot profile | `GET <site>/player/{ucid}` | `public` | `pilot_profile` for one UCID |
| Carrier | `GET <site>/carrier` | `public` | `carrier_board` — one row per pilot and one column per UTC day; `?airframe=` and `?server=` narrow the same read. Served only when the site stores `pages.carrier: true`; switched off, the address answers the not-found page and no read runs |
| One carrier record | `GET <site>/carrier/{ucid}` | `public` | `carrier_record` for one UCID: totals, the six badges over the whole history, one page of passes. A pilot with no trap on this site answers the not-found page |
| One trap sheet | `GET <site>/carrier/trap/{id}` | `public` | `trap_sheet`, answered as `image/png` ONLY for the signed-in viewer's own pass on this site's servers: every other request — anonymous, another pilot, another site, a NULL sheet — answers the not-found page with `404`, so the route never confirms a trap id. No bytes are read unless the rule holds |
| My statistics | `GET <site>/me` | `public` | `my_statistics` for the request's own identity; anonymous visitors get the sign-in control, never a redirect. The page also carries the viewer's own carrier section: `carrier_available` gates it (no `traps` table, no section), and `carrier_record` answers the list and the trap sheets of the viewer's own passes |
| A framed page | `GET <site>/<page>?embed=1` | `public` | the same page with the site's chrome removed: no top bar, menu, search box, language pill, sign-in chip or footer (`site_pages.embed_requested`). The value is read from the query string, never a typed route parameter. A private address — `/me`, the AAR download, a private trap sheet, the squadron apply/withdraw/manage doors — answers the not-found document instead (`embed_refused`, `site_pages.embed_not_found`) |
| Support | `GET <site>/tickets` | `public` | `list_tickets` (mine, for the selection's statuses) |
| One ticket | `GET <site>/tickets/{id}` | `public` | `get_ticket` — the read that admits the reporter and marks the ticket seen — plus `ticket_transcript` for a closed ticket's frozen snapshot. The page's menu carries the caller's own unread figure (`ticket_unread_mine`, `site_pages.nav_badge`) |
| A thread's live fragment | `GET <site>/tickets/{id}/thread` | `public` | the same chain, rendered by the page's own partials as a `{"targets": {"tk-thread": …, "tk-count": …}, "state": …}` map: the page polls it, writes the markup in place and stops once the state says the ticket closed |
| One attachment | `GET <site>/tickets/{id}/files/{message_id}/{ordinal}` | `public` | the stored file of a row the caller's own transcript answered with; a hidden note's row, a wiped file and another reporter's ticket answer the not-found page |

Two asset routes exist beside the pages: `GET <site>/theme.css` serves the site's palette sheet
(the `theme.preset` sheet, or the `theme.expert` block wrapped in one `:root` rule) and
`GET <site>/logo.png` serves `branding.logo` (a raster suffix only). Both are `public`; the logo
route reads one file from the config directory per request. A third asset is NOT a site route: the
embed widget ships at the installation's fixed surface as `GET /static/embed.js`
(`services/webservice/static/embed.js`).

**`?embed=1` and the widget.** Any site page answers a chrome-less copy when its query carries
`embed=1` — the top bar, menu, search box, language pill, sign-in chip and footer leave the document
and the page keeps its content. The flag is not a second per-page switch: the menu (`nav`) still
decides which pages exist, so embed follows it. The shipped widget is one IIFE (no dependency, no
window global): it turns each `[data-dcssb]` host into a single lazy iframe on `<url>?embed=1`
(`data-theme` adds `&theme=`, an existing query is preserved via `URL`/`URLSearchParams`), applies a
height only to the frame that sent it and only when that frame's `origin` matches the iframe's own
origin (clamped 120..4000), and posts a `dcssb-embed-resize` re-measure per frame on a throttled
window resize. The console's settings card previews the site own-origin, which is why `'self'` is
never dropped from `frame-ancestors`.

**`frame-ancestors` is stamped by ONE ASGI layer.** Every response under a served site's prefix
leaves with `Content-Security-Policy: frame-ancestors 'self' <origins>` — `'self'` alone for a site
that declares no `embed:` block. `SiteFrameGuard`
(`site_pages.install_site_frame_guard`, installed once on the application) resolves the owning site
from the request's PATH, so it covers the gate's own document, a site page, a JSON sibling and the
framework's own `404`/`405` alike — a route-level endpoint wrapper would miss the method-mismatch
answers Starlette produces before any endpoint runs, and a `POST`-only door answered a GET with an
unframed `405`. No `X-Frame-Options` header is ever sent: it cannot express a per-site origin list,
and `SAMEORIGIN` would break every customer's domain. The site's `embed.origins` is read live
(`site_pages._live_site`, `sites.live_catalog`), so a saved origin list takes effect on the next
request with no reload.

**The per-server page's two live blocks are cached reads.** Weather (`getFog`) and the public
extensions render are RPCs to the game server, so `site_reads.live_read` answers the snapshot the
process holds and refreshes it in the background on a 300 s window — the same window the bot's
status embed caches `getFog` under. A `down` or `failed` snapshot stands for 20 s only, and one that
contradicts the roster is never served at all: a server that has started since the read is refreshed
at once rather than reported as off. The weather itself comes from the mission object the read holds;
when that block is EMPTY — a page served by a process whose mission copy carries the name, map and
slots but not the weather — the read asks the game server `getWeatherInfo` (the command the bot's
own listener uses) under the same short bound, and recomposes the block again on every view so a
mission that publishes its figures late cannot hide them for a whole window. A page view never waits
on any of it, and a block with nothing to read states why in one sentence instead of drawing empty
instruments.

**There is NO write route on this surface.** The site reads; a visitor cannot post, change or
store anything through it, and the only interactive element that leaves the page is the sign-in
control, which uses the console's existing auth routes. A write belongs to the console, behind its
capability and scope gates.

The nav is declared once in `site_pages` (`NAV_PATHS`, `NAV_LABELS`, `SERVED_NAV_IDS`): a site's
`nav:` list selects and orders the ids, and an id without a served page renders no entry.

**The words the figures use.** Three words are fixed, and a page that uses one of them means it:

- **Sortie** — one FLIGHT. It starts when the aircraft is airborne (a takeoff, or a birth with no
  airbase behind it — an air start) and it ends however it ends. The source is `missionstats`:
  `mv_site_air_starts` for the counts, `plugins.missionstats.aar.reconstruct_sorties` for the
  outcomes. Without that plugin no air start can be seen, so every sortie figure is the recorded
  takeoff sum and the page says "recorded takeoffs" rather than implying a flight count it cannot
  make.
- **Session** — one `statistics` row: a seat taken until it is left. One session can hold several
  flights, so a session count never stands in for a sortie count; it is the right figure where the
  question is how often a MODULE is used (`mv_statistics.usage`).
- **Takeoff** — the `takeoffs` column of `statistics`: the floor a sortie count is built on.

Per pilot a sortie count is `GREATEST(takeoffs, event starts)` — never lower than the statistics
figure, so a period the event stream does not cover loses no flight. Site-wide it is takeoffs PLUS
air starts, because the two sets are disjoint and no flight is in both. The column names follow the
words: `mv_site_pilot_totals` carries `sessions`, `mv_site_aircraft` carries `takeoffs`, and
`mv_serverstats."totalSorties"` is a LEGACY name for a session count, which the REST API publishes
as `totalSessions`.

## The Statistics page (GET /statistics)

The console's period view: is the community growing, do new players stay, when do they fly, which
missions, theatres and modules do they pick. The period chips are the bot's own `PeriodFilter`
vocabulary (all time, today, yesterday, 24 hours, 7/30/90 days, 6 months, 12 months), so the page
can never offer a period the read does not understand.

**The player series follows the chosen period.** `unique_users` takes the filter's WHERE clause — the
same clause every other read takes — and builds its date series from its own rows, so `today` and
`yesterday` are the filter's calendar days rather than an interval guessed at the page. Past
`UNIQUE_USERS_WEEKLY_AFTER_DAYS` (90 days, and for `all`) the read buckets by WEEK and returns
`unique_users_grain`, which is what lets the card change from "Players per day" to "Players per
week" instead of drawing a year of bars.

**The player card is a COLUMN chart, and the height is the count.** `daily_chart` draws one column
per bucket, stacked returning (on the axis) under new, all against ONE y axis — the axis tops out at
the first 1/2/5 × 10ⁿ multiple above the peak, so the busiest bucket is the tallest bar and the
gridlines are numbers a reader divides in the head. The bucket's total is printed ABOVE its
column, so the card is readable without measuring against the axis, and a bucket with no session
draws a zero column rather than a gap: for a count, "nobody flew" is data. The axis THINS rather
than turns (`_label_plan`, `DATE_PITCH`, `COUNT_PITCH`): it prints as many `MM-DD` dates as the
width holds (a dozen or so) and a count over as many bars as fit, so a 30-day series labels every
second date but keeps a number over every bar, and a 90-day series prints 15 dates and 30 numbers.
Every bar keeps both figures in its tooltip, and no label is ever drawn at an angle. The geometry is
computed here and printed by `_statistics_body.html`; no charting library ships.

| Page | Route | Capability | Roles | Read |
|------|-------|------------|-------|------|
| Statistics | `GET /statistics` | `statistics.view` | `Admin` | `get_server_statistics` (action, `plugins/monitoring/actions.py`) |

**One read, one definition of every number.** The page renders the same `get_server_statistics`
action the Discord `/serverstats` report draws from, so the console and the report cannot disagree
about a figure. The page opens no query of its own; the two figures it DERIVES (sessions per active
player per week, the per-week retention share) plus the two formatting helpers are computed once, in
`pages/statistics.py`, from the payload's own numbers.

**Admin-only, and no scope of its own.** `/serverstats` is Admin-only and installation-wide, so the
page is too: the action applies no scope, and a filter added at the page would still have counted
rows the caller may not see. A non-Admin door has to be scoped where the server NAME is resolved,
never by filtering this payload.

**The non-Admin door is the server page's Statistics tab** (`GET /fleet/<server>?tab=statistics`).
It renders the same body for ONE server, and the name it passes is the one the server page already
resolved through the scoped source — so the tab adds no capability and no scope rule: whoever may
open the page may read the figures of the server they opened, and it never reads installation-wide.
The body is shared (`pages/statistics.statistics_body`, `templates/_statistics_body.html`), so a
card added for the page appears in the tab with no second edit. The per-server comparison table and
the scope selector stay on the page: one compares servers, the other picks one, and the tab is
already a single server.

**Distinct is not summable.** The KPI's unique-player figure is a `COUNT(DISTINCT …)` over the whole
scope; the per-server table counts each player once PER SERVER. The page states the difference in
one sentence beside the table and the KPI's qualifier carries the word "distinct".

**What it deliberately does not carry.** No live figure (players online, a mission's runtime) and no
node fact (queue depth, pool health): those answer "what is happening now" and belong to the
dashboard and its Load tab. The page's test pins their absence.

**Window.** The period chips (`All time` / `Today` / `Yesterday` / `24 hours` / `7 days` /
`30 days` / `90 days` / `6 months` / `12 months`) are the bot's own `PeriodFilter` names (`all` /
`today` / `yesterday` / `day` / `week` / `month` / `quarter` / `halfyear` / `year`), so the page
offers exactly the periods the read understands. The three windowed cards (retention, sessions per
player, hour-of-day profile) read a fixed twelve-week window (`window_days=84`), which each card
states in its own meta line — a short period changes the period reads, not that window.

**Controls are links.** Period and scope are GET parameters (`?period=`, `?server=`), so the page
works with JavaScript off. A CSV export is not part of this page yet.

## The dashboard's Load tab (`/?tab=load`)

The console's operational view: how the servers are running RIGHT NOW — a fixed-width live window,
node health, and the technical series. Nothing period-based lives here; that is `/statistics`.

| Tab | Route | Capability | Read |
|-----|-------|------------|------|
| Load | `GET /?tab=load` | `dashboard.view` (the console's own) | `get_load_statistics` (action, `plugins/monitoring/actions.py`) |

**Load is the one tab that is not a table.** The strip's other keys are read-model table names
(`pages/dashboard.TABS` is `TABLE_COLUMNS` plus `LOAD_TAB`). Load has no table, so `tab_capability`
returns the console's own capability for it, `_tab_count` answers `None` (the template omits the
badge rather than printing `0`) and `_tab_problem` stays empty (no dot). `_state.html` branches on
the key: `_load_panel.html` instead of `_table.html`. No table spec is faked.

**One row per server per minute.** `services/monitoring/service.py` writes `serverstats` once a
minute per server, so a node's series is the SUM of its servers' rows and the chart can move no
faster than the write. The window is fixed width with its right edge on "now": 1 h = 60 × 1 min,
6 h = 72 × 5 min, 24 h = 288 × 5 min, 7 d = 168 × 1 h, 30 d = 720 × 1 h. The buckets are
`date_trunc`/`AVG`/`SUM` in SQL (`plugins/monitoring/stats_read.py:load_series`), never in the
browser, and a bucket with no rows answers `None` — a gap in the line, never a zero.

**The 60 s tick is the only cadence.** `pages/dashboard.LOAD_REFRESH_SECONDS` (60) governs a
server-side cache of the payload, keyed by (scale, node, server). The live stream re-renders every
couple of seconds while the tab is open; inside one minute every render gets the SAME payload, so the
fragment hashes the same and `pages/live.py` sends nothing. A new sample is one frame per minute.

**The chart is one more swap target.** `pages/live.py:LOAD_TARGET` (`load-panel`) carries
`_load_panel.html`, rendered only while the Load tab is in force, by both the SSE stream and the
polling fallback. No charting library ships: the geometry is computed in `pages/dashboard.py` and the
template prints it. Ids inside the SVG are `zlib.crc32`-derived (`_svg_id`) — `hash()` is salted per
process, and a gradient id that changed between two renders would resolve to nothing.

**A hidden tab keeps no stream.** `static/shell.js` closes the EventSource on `visibilitychange`
(hidden) and reopens it when the tab is shown, so a console left in the background does not hold one
of the browser's six connections per origin. A page restored from the back/forward cache reconnects
through `pageshow` and receives a full snapshot — which is the whole window again, read fresh. If
the stream is unavailable the script falls back to polling `/api/dashboard/fragments`, and says so
in words.

**Scope is bounded on the ROUTE, not in the action.** The selector offers Cluster / Node / Server
from the caller's own scoped source; a named node or server outside it is refused with the console's
403. A RESTRICTED caller is offered SERVER scope only: a node's series sums every server on that
node, so node (or cluster) scope would read rows they may not see. The scope TOKEN is cleaned with
`MAX_SCOPE_TOKEN` and not with the sort-column cap: a server name is longer than a sort key, and a
truncated name matches nothing — which reads to the reader as a 403 for a server they just picked.

**Picking a card SWAPS the chart.** The big chart draws one pair of series; the four cards draw the
other four, so a card whose graph is currently big shows the default (players/CPU) pair instead
(`LOAD_MINI_SLOTS`, `load_minis`). Every graph is on the page exactly once, and the pair that leaves
the big chart lands in the card just picked, so nothing has to be reloaded to get it back.

**No monitoring plugin, no tab.** The tab's read (`get_load_statistics`) ships with the optional
monitoring plugin, so `allowed_tabs` drops the tab when that action is not registered — the strip
and the render read the same answer, and `?tab=load` falls back to the default tab rather than
drawing a panel nothing can feed (`load_tab_available`).

**The panel's own state rides on the stream URL.** The stream and the polling fallback ask for their
fragments in a SEPARATE request, so `load_context` stores the RESOLVED scale, scope and graph on the
request and `live.page_context` puts them on the stream URL. A URL without them re-renders the panel
at the defaults one tick later, which makes every control look dead.
