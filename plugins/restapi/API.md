# RestAPI Endpoints Documentation

This documentation is automatically generated from the mounted route table (`plugins/restapi/generate_docs.py`). It covers both surfaces: `/api/v1`, the machine API, and the legacy routes.

> [!WARNING]
> The legacy surface (`/instance/...`, `/airbase`, `/stats`, ...) is **deprecated**. It is kept because clients exist that call it, and it will shrink rather than grow; new work belongs on `/api/v1`.

119 routes: 70 on `/api/v1`, 49 legacy.

## Table of Contents

- [Info](#info)
- [Servers](#servers)
- [Nodes](#nodes)
- [Mission](#mission)
- [Airbase](#airbase)
- [Statistics](#statistics)
- [Replays](#replays)
- [Logs](#logs)
- [Utilities](#utilities)
- [Credits](#credits)
- [Instance Control](#instance-control)
- [Node Control](#node-control)
- [Mission Control](#mission-control)
- [Schema Models Reference](#schema-models-reference)

## Machine API v1

`/api/v1` is the machine surface: one HTTP route per endpoint row. The prefix is fixed — a `prefix:` in the plugin config moves the legacy routes and never these.

A row declares no parameters: `{name}` segments of the path are path parameters, every other parameter of a `GET` is a query parameter, and every other parameter of a write is a JSON body field. An answer is the envelope `{"status", "message", "code", **data}`: `status` is `ok` or `error`, `code` is present only when the action seam itself refused or failed, and the action's own fields ride beside them.

70 routes: 67 declared endpoint rows and 3 hand-written routes for the answers a row cannot carry (a file, an image, a multipart body). Both kinds are marked `v1` in the Surface column; the groups that hold only legacy rows follow them.

Who may call a route is `max(the risk class's floor, the configured policy)`: a `read` row needs nothing on a network the operator left open, every other mounted class needs an API key on every network, and a configured policy can raise a floor but never lower one.

---

## Summary Overview

| API | Method | Surface | Parameters | Description |
|-----|--------|---------|------------|-------------|
| /airbase | GET | legacy | server_name: string, airbase_name: string | Get information for a given airbase on a given server. |
| /airbase/atis | GET | legacy | server_name: string, airbase_name: string | Get ATIS information for an airbase on a given server. |
| /airbase/capture | POST | legacy | server_name: string, airbase_name: string, coalition: int | Capture the airbase. |
| /airbase/warehouse | GET | legacy | server_name: string, airbase_name: string | Get warehouse information for an airbase on a given server. |
| /airbase/warehouse/item | POST | legacy | server_name: string, airbase_name: string, item: string, value: int | Set warehouse item quantity for an airbase on a given server. |
| /airbases | GET | legacy | server_name: string | Get a listing of all airbases on a given server. |
| /api/v1/leaderboard | GET | v1 | [metric: string], [period: string], [sort: string], [direction: string], [server_name: string], [offset: int], [limit: int] | The fleet's rankings: one metric per board, one bounded page at a time. |
| /api/v1/nodes/{node_name}/logs | GET | v1 | node_name: string | The bot log files of one node, newest first. |
| /api/v1/nodes/{node_name}/logs/{file} | GET | v1 | node_name: string, file: string, [contains: list[string] \| None], [level: string \| None], [since: string \| None], [until: string \| None], [lines: int], [tail: bool], [cursor: string \| None] | The entries of one bot log file of a node, filtered, bounded and resumable. |
| /api/v1/nodes/{node_name}/offline | POST | v1 | node_name: string, [maintenance: bool] | Stop every in-service server of one node through the popup chain and mark them maintenance. |
| /api/v1/nodes/{node_name}/online | POST | v1 | node_name: string, [clear_all: bool] | Revert exactly the maintenance an offline set and leave the starts to the scheduler. |
| /api/v1/nodes/{node_name}/restart | POST | v1 | node_name: string, [force: bool] | Restart the bot process on one node; its DCS servers are separate processes and keep running through it. |
| /api/v1/nodes/{node_name}/shutdown | POST | v1 | node_name: string, [force: bool] | Shut the bot process on one node down; nothing in this API can bring the node back. |
| /api/v1/players | GET | v1 | [nick: string], [ucid: string], [discord_id: string], [at: string], [limit: int], [offset: int] | Find players by name, UCID or Discord link — one selector is required. |
| /api/v1/players/{ucid} | GET | v1 | ucid: string | One player's profile and per-server break-down. |
| /api/v1/players/{ucid}/credits | GET | v1 | ucid: string, [campaign: string] | One player's credits in a campaign, with the squadrons' split of it. |
| /api/v1/players/{ucid}/events | GET | v1 | ucid: string, [start_time: string], [end_time: string], [event: string], [type: string], [limit: int], [offset: int] | One player's rows of the combat log, in a time window. |
| /api/v1/players/{ucid}/modules | GET | v1 | ucid: string, [period: string] | One player's rows per airframe over a period. |
| /api/v1/players/{ucid}/progress | GET | v1 | ucid: string, [period: string] | One player's flights over time, with the return rate and K/D — over the fleet, not one server. |
| /api/v1/players/{ucid}/refuelings | GET | v1 | ucid: string, [module: string], [tanker: string] | One player's air-to-air refuellings per airframe and tanker. |
| /api/v1/players/{ucid}/server | GET | v1 | ucid: string | The server one player is flying on right now. |
| /api/v1/players/{ucid}/sorties | GET | v1 | ucid: string, [server_name: string], [start_time: string], [end_time: string], [limit: int], [offset: int] | One player's completed sorties, newest first, reconstructed from the event stream. |
| /api/v1/players/{ucid}/squadrons | GET | v1 | ucid: string | The squadrons one player is on. |
| /api/v1/players/{ucid}/standing | GET | v1 | ucid: string, [period: string] | Where one player stands in the fleet's K/D cohort, with the band cuts — over the fleet, not one server. |
| /api/v1/players/{ucid}/stats | GET | v1 | ucid: string, [period: string], [server_name: string] | One player's statistics over a period, over the fleet or one server. |
| /api/v1/players/{ucid}/traps | GET | v1 | ucid: string, [limit: int], [offset: int] | One player's carrier passes, newest first, one page at a time. |
| /api/v1/players/{ucid}/traps/{trap_id}/image | GET | v1 | ucid: string, trap_id: int | The recorded image of one player's carrier pass. |
| /api/v1/players/{ucid}/weapons | GET | v1 | ucid: string, [period: string] | One player's weapon employment and PK over a period. |
| /api/v1/replays | GET | v1 | [pilot: string], [server_name: string], [date_from: string], [date_to: string], [offset: int], [limit: int] | One page of the replay index, newest first. |
| /api/v1/replays/pilots | GET | v1 | [query: string], [limit: int] | Pilot names the recordings carry, for the index's filter. |
| /api/v1/replays/{recording_id} | GET | v1 | recording_id: string | One recording and the aircraft it carries. |
| /api/v1/replays/{recording_id}/download | GET | v1 | recording_id: string, [flight: string] | One recording's file, or one flight trimmed out of it. |
| /api/v1/servers | GET | v1 |  | List every DCS server with its status and running mission. |
| /api/v1/servers/{server_name} | GET | v1 | server_name: string | One server's status, mission, map, player count and its DCS inventory. |
| /api/v1/servers/{server_name}/airbases | GET | v1 | server_name: string | Every airbase of the mission a server is running. |
| /api/v1/servers/{server_name}/airbases/{airbase_name} | GET | v1 | server_name: string, airbase_name: string | One airbase's information, with its MGRS grid and magnetic variation. |
| /api/v1/servers/{server_name}/airbases/{airbase_name}/atis | GET | v1 | server_name: string, airbase_name: string | An airbase's ATIS: wind, pressure, clouds, visibility and the active runways. |
| /api/v1/servers/{server_name}/airbases/{airbase_name}/capture | POST | v1 | server_name: string, airbase_name: string, coalition: int | Capture an airbase for a coalition. |
| /api/v1/servers/{server_name}/airbases/{airbase_name}/warehouse | GET | v1 | server_name: string, airbase_name: string | An airbase's warehouse stock, with its unlimited flags. |
| /api/v1/servers/{server_name}/airbases/{airbase_name}/warehouse/{item} | PUT | v1 | server_name: string, airbase_name: string, item: string, value: int | Set one warehouse item's count on an airbase. |
| /api/v1/servers/{server_name}/extensions | GET | v1 | server_name: string | A server's public extension render: name, version, value and the withheld count. |
| /api/v1/servers/{server_name}/logs | GET | v1 | server_name: string | The DCS log files of one server, newest first. |
| /api/v1/servers/{server_name}/logs/{file} | GET | v1 | server_name: string, file: string, [contains: list[string] \| None], [level: string \| None], [since: string \| None], [until: string \| None], [lines: int], [tail: bool], [cursor: string \| None] | The entries of one DCS log file of a server, filtered, bounded and resumable. |
| /api/v1/servers/{server_name}/mission | GET | v1 | server_name: string | The mission currently running on a server. |
| /api/v1/servers/{server_name}/mission/bullseyes | GET | v1 | server_name: string | Both coalitions' bullseyes of the mission a server is running. |
| /api/v1/servers/{server_name}/mission/drawings | GET | v1 | server_name: string | The mission's drawing objects, grouped by drawing layer. |
| /api/v1/servers/{server_name}/mission/groups | GET | v1 | server_name: string, [coalition: string], [group_type: string] | Every group of one coalition in the running mission. |
| /api/v1/servers/{server_name}/mission/groups/{group} | GET | v1 | server_name: string, group: string, [coalition: string], [group_type: string] | One group of one coalition, with its units, its waypoints and its raw mission definition. |
| /api/v1/servers/{server_name}/mission/groups/{group}/waypoints | GET | v1 | server_name: string, group: string, [group_type: string] | The lat/lon waypoints of one group, ordered by the mission's own index. |
| /api/v1/servers/{server_name}/mission/load | POST | v1 | server_name: string, mission: string \| int, [modify_mission: bool], [use_orig: bool], [expected_name: string], [preset: string \| object \| list[any] \| None], [preset_name: string \| None], [announce: bool] | Load a specific mission on a server. |
| /api/v1/servers/{server_name}/mission/pause | POST | v1 | server_name: string | Pause the running mission on a server. |
| /api/v1/servers/{server_name}/mission/restart | POST | v1 | server_name: string, [modify_mission: bool], [use_orig: bool] | Restart the current mission on a server. |
| /api/v1/servers/{server_name}/mission/rotate | POST | v1 | server_name: string, [modify_mission: bool], [use_orig: bool] | Rotate to the next mission in the server's rotation. |
| /api/v1/servers/{server_name}/mission/units/{unit} | GET | v1 | server_name: string, unit: string | One unit's state: position, loadout, navaids, waypoints and the pilot flying it. |
| /api/v1/servers/{server_name}/mission/unpause | POST | v1 | server_name: string | Unpause the paused mission on a server. |
| /api/v1/servers/{server_name}/mission/weather | GET | v1 | server_name: string, [mission: int \| string], [original: bool] | The mission FILE's weather as a MizEdit preset document, not live weather — /servers/{server_name}/weather is the live read. |
| /api/v1/servers/{server_name}/missions | GET | v1 | server_name: string | A server's configured missions, its rotation state and the 1-based active index. |
| /api/v1/servers/{server_name}/missions | POST | v1 | server_name: string, [file: string \| None], [filename: string \| None], [load_after: bool \| None] | Upload a .miz mission to a server, replacing one of the same name. |
| /api/v1/servers/{server_name}/players | GET | v1 | server_name: string | The players sitting in a slot on a server, with the per-coalition seat counts. |
| /api/v1/servers/{server_name}/restart | POST | v1 | server_name: string | Restart a RUNNING, PAUSED or STOPPED server. A SHUTDOWN one takes startup_server. |
| /api/v1/servers/{server_name}/shutdown | POST | v1 | server_name: string, [force: bool], [maintenance: bool] | Shut a RUNNING or PAUSED server down to SHUTDOWN. Ending its process instead is stop_server. |
| /api/v1/servers/{server_name}/start | POST | v1 | server_name: string, [mission: int \| string \| None] | Start a STOPPED server. A RUNNING or PAUSED one takes restart_server; a SHUTDOWN one takes startup_server. |
| /api/v1/servers/{server_name}/startup | POST | v1 | server_name: string, [modify_mission: bool], [use_orig: bool], [maintenance: bool], [preset: string \| object \| list[any] \| None], [preset_name: string \| None], [announce: bool], [mission: int \| string \| None] | Boot a SHUTDOWN server (the DCS-level Startup). A STOPPED one takes start_server. |
| /api/v1/servers/{server_name}/stop | POST | v1 | server_name: string | Stop a RUNNING or PAUSED server, ending its process. A DCS-level shutdown that keeps it registered is shutdown_server. |
| /api/v1/servers/{server_name}/weather | GET | v1 | server_name: string | The RUNNING mission's live weather: temperature, pressure, visibility, clouds and wind. |
| /api/v1/squadrons | GET | v1 |  | Every squadron with its figures, its command posts and its roster size. |
| /api/v1/squadrons/{squadron_id} | GET | v1 | squadron_id: string | One squadron: its standing and its roster. |
| /api/v1/squadrons/{squadron_id}/credits | GET | v1 | squadron_id: string, [campaign: string] | One squadron's credit split in a campaign. |
| /api/v1/squadrons/{squadron_id}/members | GET | v1 | squadron_id: any | One squadron's roster. |
| /api/v1/stats | GET | v1 | [server_name: string] | The community's headline figures over the fleet or one server. |
| /api/v1/stats/activity | GET | v1 | [server_name: string], [window: string] | Playtime, pilots and sorties per ISO week over the fleet or one server. |
| /api/v1/stats/aircraft | GET | v1 | [server_name: string], [limit: int] | The most-flown airframes of the fleet or one server, by playtime. |
| /api/v1/stats/carriers | GET | v1 | [server_name: string], [airframe: string] | The carrier board: every pilot's record and one column per pass. |
| /api/v1/stats/carriers/{ucid} | GET | v1 | ucid: string, [server_name: string], [offset: int] | One pilot's carrier record, one page of passes at a time. |
| /api/v1/stats/hours | GET | v1 | [server_name: string] | Flight time by UTC hour of day and by ISO weekday. |
| /api/v1/utilities/coordinates | GET | v1 | [value: string], [server: string] | One coordinate in every form the bot produces, measured in a running server's own DCS. |
| /convertCoordinates | GET | legacy | server_name: string, coordinates: string | Convert provided coordinate string into other formats. |
| /credits | POST | legacy | nick: string, [date: string \| None], [campaign: string \| None] | Get campaign credits for players |
| /current_server | GET | legacy | nick: string, [date: string \| None] | Server name a player is flying on |
| /events | GET | legacy | ucid: string, start_time: datetime, end_time: datetime, [event: string \| None], [init_type: string \| None], [offset: int \| None], [limit: int \| None] | Get mission events for players |
| /getuser | POST | legacy | [nick: string], [discord_id: string] | Get users by name |
| /greenieboard | POST | legacy | [date: string \| None], [server_name: string \| None] | Get a greenieboard |
| /highscore | GET | legacy | [server_name: string], [period: string], [limit: int] | Get highscore statistics for players |
| /instance/mission/load | POST | legacy | server_name: string, mission_name: string | Load a mission on a given server. |
| /instance/mission/pause | POST | legacy | server_name: string | Pause the mission on a given server. |
| /instance/mission/restart | POST | legacy | server_name: string, [run_extensions: bool], [use_orig: bool], [when_empty: bool] | Restart the mission on a given server. |
| /instance/mission/unpause | POST | legacy | server_name: string | Unpause the mission on a given server. |
| /instance/missions | GET | legacy | server_name: string | Return all missions for a given server. |
| /instance/restart | POST | legacy | server_name: string | Restart a server. |
| /instance/shutdown | POST | legacy | server_name: string, [force: bool], [maintenance: bool], [when_empty: bool] | Shut a server down (terminates the DCS process). |
| /instance/start | POST | legacy | server_name: string | Start a server. |
| /instance/stop | POST | legacy | server_name: string | Stop a server. |
| /leaderboard | GET | legacy | what: string, [order: string], [query: string \| None], [limit: int \| None], [offset: int \| None], [server_name: string \| None] | Get leaderbord information |
| /linkme | POST | legacy | discord_id: string, [force: bool] | Link your Discord account to your DCS account |
| /mission/bullseyes | GET | legacy | server_name: string | Get the bullseye coordinates for blue and red coalitions in the current mission. |
| /mission/drawings | GET | legacy | server_name: string | Get mission drawing objects grouped by drawing layer. |
| /mission/group | GET | legacy | server_name: string, coalition: string, group_name: string, [group_type: string \| None] | Get details for a single group in the current mission. |
| /mission/group/waypoints | GET | legacy | server_name: string, group_name: string, group_type: string | Get the lat/lon waypoints for a named group in the current mission. |
| /mission/groups | GET | legacy | server_name: string, coalition: string, [group_type: string \| None] | Get all groups in the currently running mission for a coalition. |
| /mission/unit | GET | legacy | server_name: string, unit_name: string | Get mission unit data including current position, loadout, navaids, and waypoints. |
| /mission/upload | POST | legacy | server_name: string, file: string, filename: string, load_after: bool | Upload a .miz mission file to the server. |
| /modulestats | POST | legacy | nick: string, [date: string \| None], [server_name: string \| None] | Get module statistics |
| /node/restart | POST | legacy | [node_name: string \| None], [force: bool] | Restart a node, or all nodes. The bot reloads its configuration. |
| /player_info | POST | legacy | nick: string, [date: string \| None], [server_name: string \| None] | Get player information |
| /player_squadrons | POST | legacy | nick: string, [date: string \| None] | List of player squadrons |
| /refuelings | GET | legacy | ucid: string, [module: string \| None], [tanker: string \| None], [start_time: datetime \| None], [end_time: datetime \| None] | Get refueling stats for players |
| /server_attendance | GET | legacy | [server_name: string] | Get detailed server attendance statistics |
| /servers | GET | legacy | [server_name: string \| None] | List all servers, the active mission (if any) and the active extensions |
| /serverstats | GET | legacy | [server_name: string] | List the statistics of a whole group |
| /squadron_credits | POST | legacy | name: string, [campaign: string] | Squadron campaign credits |
| /squadron_members | POST | legacy | name: string | List squadron members |
| /squadrons | GET | legacy | [limit: int], [offset: int] | List all squadrons and their roles |
| /stats | POST | legacy | nick: string, [date: string \| None], [server_name: string \| None], [last_session: bool \| None] | Get player statistics |
| /topkdr | GET | legacy | [limit: int], [offset: int], [server_name: string] | Get top KDR statistics for players |
| /topkills | GET | legacy | [limit: int], [offset: int], [server_name: string] | Get top kills statistics for players |
| /traps | POST | legacy | nick: string, [date: string \| None], [limit: int \| None], [offset: int \| None], [server_name: string \| None] | Get traps for players |
| /traps/img | GET | legacy | trap_id: int | Get trap image for a player |
| /trueskill | GET | legacy | [limit: int], [offset: int], [server_name: string] | Get TrueSkill:tm: statistics for players |
| /weaponpk | POST | legacy | nick: string, [date: string \| None], [server_name: string \| None] | Get PK statistics for all weapons of a specific players |

---

## Info

### `GET` `/api/v1/servers`

**Surface:** v1

**Summary:** List every DCS server with its status and running mission.

**Response:** `ServerListResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}`

**Surface:** v1

**Summary:** One server's status, mission, map, player count and its DCS inventory.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `ServerInfoResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/extensions`

**Surface:** v1

**Summary:** A server's public extension render: name, version, value and the withheld count.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/players`

**Surface:** v1

**Summary:** The players sitting in a slot on a server, with the per-coalition seat counts.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/weather`

**Surface:** v1

**Summary:** The RUNNING mission's live weather: temperature, pressure, visibility, clouds and wind.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `ActionResultEnvelope`

---

### `GET` `/current_server`

**Surface:** legacy

**Summary:** Current Server

**Description:** Server name a player is flying on

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | query | **Yes** | - | Nick |
| `date` | `string \| None` | query | No | - | Date |

**Response:** `string | None`

---

### `POST` `/getuser`

**Surface:** legacy

**Summary:** User list

**Description:** Get users by name

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | form | No | - | Nick |
| `discord_id` | `string` | form | No | - | Discord Id |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `list[UserEntry]`

#### Response Example

```json
[
  {
    "current_server": "My Fancy Server",
    "date": "2025-08-07T12:00:00",
    "discord_id": 123456789012345678,
    "nick": "Player1",
    "ucid": "aabbccddeeffgghhiiffkk1234567890"
  }
]
```

---

### `POST` `/linkme`

**Surface:** legacy

**Summary:** Link Discord to DCS

**Description:** Link your Discord account to your DCS account

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `discord_id` | `string` | form | **Yes** | - | Discord user ID (snowflake) |
| `force` | `bool` | form | No | `False` | Force the operation |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `LinkMeResponse`

#### Response Example

```json
{
  "rc": 2,
  "timestamp": "2025-08-09T12:00:00+00:00",
  "token": "1234"
}
```

---

### `POST` `/player_squadrons`

**Surface:** legacy

**Summary:** Player Squadrons

**Description:** List of player squadrons

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | form | **Yes** | - | Nick |
| `date` | `string \| None` | form | No | - | Date |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `list[PlayerSquadron]`

#### Response Example

```json
[
  {
    "image_url": "https://example.com/squadron-logo.png",
    "name": "Red Devils"
  }
]
```

---

### `GET` `/server_attendance`

**Surface:** legacy

**Summary:** Server Attendance Statistics

**Description:** Get detailed server attendance statistics

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | No | - | Server Name |

**Response:** `ServerAttendanceStats`

#### Response Example

```json
{
  "current_players": 8,
  "daily_trend": [
    {
      "date": "2025-12-24",
      "unique_players": 15
    },
    {
      "date": "2025-12-25",
      "unique_players": 18
    }
  ],
  "discord_members_24h": 12,
  "discord_members_30d": 65,
  "discord_members_7d": 28,
  "top_missions": [
    {
      "mission_name": "Training Map",
      "playtime_hours": 1200
    },
    {
      "mission_name": "Combat Mission",
      "playtime_hours": 800
    }
  ],
  "top_modules": [
    {
      "module": "F/A-18C",
      "playtime_hours": 800,
      "total_uses": 127,
      "unique_players": 45
    }
  ],
  "top_theatres": [
    {
      "playtime_hours": 2500,
      "theatre": "Caucasus"
    },
    {
      "playtime_hours": 347,
      "theatre": "Syria"
    }
  ],
  "total_deaths": 567,
  "total_kills": 892,
  "total_playtime_hours_24h": 45.5,
  "total_playtime_hours_30d": 720.8,
  "total_playtime_hours_7d": 180.2,
  "total_pvp_deaths": 189,
  "total_pvp_kills": 234,
  "total_sessions": 1245,
  "total_sorties": 1245,
  "unique_players_24h": 15,
  "unique_players_30d": 85,
  "unique_players_7d": 35
}
```

---

### `GET` `/servers`

**Surface:** legacy

**Summary:** Server list

**Description:** List all servers, the active mission (if any) and the active extensions

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string \| None` | query | No | - | Server Name |

**Response:** `list[ServerInfo]`

#### Response Example

```json
[
  {
    "address": "127.0.0.1:10308",
    "description": "Public Dedicated Server",
    "extensions": [
      {
        "name": "SRS",
        "value": "127.0.0.1:5002",
        "version": "1.9.0.0"
      }
    ],
    "max_players": 32,
    "mission": {
      "blue_slots": 20,
      "blue_slots_used": 5,
      "date_time": "2025-08-07 12:00:00",
      "name": "Training Mission",
      "red_slots": 20,
      "red_slots_used": 3,
      "restart_time": 1691424000,
      "theatre": "Caucasus",
      "uptime": 3600
    },
    "name": "DCS Server",
    "password": "secret",
    "players": [
      {
        "callsign": "Chevy 1-1",
        "nick": "Pilot1",
        "radios": [
          127500000,
          251000000
        ],
        "side": "blue",
        "unit_type": "FA-18C_hornet"
      }
    ],
    "require_pure_clients": true,
    "require_pure_models": true,
    "require_pure_scripts": true,
    "require_pure_textures": true,
    "restart_time": "2025-08-07T12:00:00",
    "status": "running",
    "weather": {
      "clouds_base": 8000,
      "clouds_density": 4,
      "clouds_thickness": 1000,
      "dust_enabled": false,
      "fog_enabled": false,
      "precipitation": 0,
      "pressure": 760.0,
      "temperature": 15.5,
      "visibility": 9999,
      "wind_direction": 270,
      "wind_speed": 5.2
    }
  }
]
```

---

### `GET` `/serverstats`

**Surface:** legacy

**Summary:** Server Statistics

**Description:** List the statistics of a whole group

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | No | - | Server Name |

**Response:** `ServerStats`

#### Response Example

```json
{
  "activePlayers": 50,
  "avgPlaytime": 120,
  "daily_players": [
    {
      "date": "2025-08-07T12:00:00",
      "player_count": 100
    }
  ],
  "totalDeaths": 50,
  "totalKills": 100,
  "totalPlayers": 100,
  "totalPlaytime": 3600,
  "totalPvPDeaths": 20,
  "totalPvPKills": 30,
  "totalSessions": 100,
  "totalSorties": 100
}
```

---

### `POST` `/squadron_members`

**Surface:** legacy

**Summary:** Squadron Members

**Description:** List squadron members

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `name` | `string` | form | **Yes** | - | Name |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `list[UserEntry]`

#### Response Example

```json
[
  {
    "current_server": "My Fancy Server",
    "date": "2025-08-07T12:00:00",
    "discord_id": 123456789012345678,
    "nick": "Player1",
    "ucid": "aabbccddeeffgghhiiffkk1234567890"
  }
]
```

---

### `GET` `/squadrons`

**Surface:** legacy

**Summary:** Squadron list

**Description:** List all squadrons and their roles

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `limit` | `int` | query | No | - | Limit |
| `offset` | `int` | query | No | `0` | Offset |

**Response:** `list[SquadronInfo]`

#### Response Example

```json
[
  {
    "description": "Elite Fighter Squadron",
    "image_url": "https://example.com/squadron-logo.png",
    "locked": true,
    "members": [
      {
        "current_server": "My Fancy Server",
        "date": "2025-08-07T12:00:00",
        "discord_id": 123456789012345678,
        "nick": "Player1",
        "ucid": "aabbccddeeffgghhiiffkk1234567890"
      }
    ],
    "name": "Red Devils",
    "role": "Squadron Leader"
  }
]
```

---

## Servers

### `POST` `/api/v1/servers/{server_name}/restart`

**Surface:** v1

**Summary:** Restart a RUNNING, PAUSED or STOPPED server. A SHUTDOWN one takes startup_server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `ServerControlResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/shutdown`

**Surface:** v1

**Summary:** Shut a RUNNING or PAUSED server down to SHUTDOWN. Ending its process instead is stop_server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `force` | `bool` | body | No | `False` | Force |
| `maintenance` | `bool` | body | No | `True` | Maintenance |

**Request Body Content-Type:** `application/json`

**Response:** `ServerControlResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/start`

**Surface:** v1

**Summary:** Start a STOPPED server. A RUNNING or PAUSED one takes restart_server; a SHUTDOWN one takes startup_server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `mission` | `int \| string \| None` | body | No | - | Mission |

**Request Body Content-Type:** `application/json`

**Response:** `ServerControlResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/startup`

**Surface:** v1

**Summary:** Boot a SHUTDOWN server (the DCS-level Startup). A STOPPED one takes start_server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `modify_mission` | `bool` | body | No | `True` | Modify Mission |
| `use_orig` | `bool` | body | No | `True` | Use Orig |
| `maintenance` | `bool` | body | No | `True` | Maintenance |
| `preset` | `string \| object \| list[any] \| None` | body | No | `''` | Preset |
| `preset_name` | `string \| None` | body | No | - | Preset Name |
| `announce` | `bool` | body | No | `False` | Announce |
| `mission` | `int \| string \| None` | body | No | - | Mission |

**Request Body Content-Type:** `application/json`

**Response:** `ServerControlResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/stop`

**Surface:** v1

**Summary:** Stop a RUNNING or PAUSED server, ending its process. A DCS-level shutdown that keeps it registered is shutdown_server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `ServerControlResultEnvelope`

---

## Nodes

### `POST` `/api/v1/nodes/{node_name}/offline`

**Surface:** v1

**Summary:** Stop every in-service server of one node through the popup chain and mark them maintenance.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `node_name` | `string` | path | **Yes** | - | Node Name |
| `maintenance` | `bool` | body | No | `True` | Maintenance |

**Request Body Content-Type:** `application/json`

**Response:** `NodeControlResultEnvelope`

---

### `POST` `/api/v1/nodes/{node_name}/online`

**Surface:** v1

**Summary:** Revert exactly the maintenance an offline set and leave the starts to the scheduler.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `node_name` | `string` | path | **Yes** | - | Node Name |
| `clear_all` | `bool` | body | No | `False` | Clear All |

**Request Body Content-Type:** `application/json`

**Response:** `NodeControlResultEnvelope`

---

### `POST` `/api/v1/nodes/{node_name}/restart`

**Surface:** v1

**Summary:** Restart the bot process on one node; its DCS servers are separate processes and keep running through it.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `node_name` | `string` | path | **Yes** | - | Node Name |
| `force` | `bool` | body | No | `False` | Force |

**Request Body Content-Type:** `application/json`

**Response:** `NodeControlResultEnvelope`

---

### `POST` `/api/v1/nodes/{node_name}/shutdown`

**Surface:** v1

**Summary:** Shut the bot process on one node down; nothing in this API can bring the node back.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `node_name` | `string` | path | **Yes** | - | Node Name |
| `force` | `bool` | body | No | `False` | Force |

**Request Body Content-Type:** `application/json`

**Response:** `NodeControlResultEnvelope`

---

## Mission

### `GET` `/api/v1/servers/{server_name}/mission`

**Surface:** v1

**Summary:** The mission currently running on a server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `MissionListResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/mission/bullseyes`

**Surface:** v1

**Summary:** Both coalitions' bullseyes of the mission a server is running.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/mission/drawings`

**Surface:** v1

**Summary:** The mission's drawing objects, grouped by drawing layer.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/mission/groups`

**Surface:** v1

**Summary:** Every group of one coalition in the running mission.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `coalition` | `string` | query | No | `''` | 'blue', 'red' or 'neutral' — required. |
| `group_type` | `string` | query | No | `''` | 'plane', 'helicopter', 'vehicle', 'ship' or 'static'; empty means every category. |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/mission/groups/{group}`

**Surface:** v1

**Summary:** One group of one coalition, with its units, its waypoints and its raw mission definition.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `group` | `string` | path | **Yes** | - | the group's name in the mission. |
| `coalition` | `string` | query | No | `''` | 'blue', 'red' or 'neutral' — required. |
| `group_type` | `string` | query | No | `''` | one of the five categories; empty searches all of them. |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/mission/groups/{group}/waypoints`

**Surface:** v1

**Summary:** The lat/lon waypoints of one group, ordered by the mission's own index.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `group` | `string` | path | **Yes** | - | the group's name in the mission. |
| `group_type` | `string` | query | No | `''` | one of the five categories — required, it picks the table the group lives in. |

**Response:** `ActionResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/mission/load`

**Surface:** v1

**Summary:** Load a specific mission on a server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `mission` | `string \| int` | body | **Yes** | - | Mission |
| `modify_mission` | `bool` | body | No | `True` | Modify Mission |
| `use_orig` | `bool` | body | No | `True` | Use Orig |
| `expected_name` | `string` | body | No | `''` | Expected Name |
| `preset` | `string \| object \| list[any] \| None` | body | No | `''` | Preset |
| `preset_name` | `string \| None` | body | No | - | Preset Name |
| `announce` | `bool` | body | No | `False` | Announce |

**Request Body Content-Type:** `application/json`

**Response:** `MissionLoadResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/mission/pause`

**Surface:** v1

**Summary:** Pause the running mission on a server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `MissionControlResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/mission/restart`

**Surface:** v1

**Summary:** Restart the current mission on a server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `modify_mission` | `bool` | body | No | `True` | Modify Mission |
| `use_orig` | `bool` | body | No | `True` | Use Orig |

**Request Body Content-Type:** `application/json`

**Response:** `MissionControlResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/mission/rotate`

**Surface:** v1

**Summary:** Rotate to the next mission in the server's rotation.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `modify_mission` | `bool` | body | No | `True` | Modify Mission |
| `use_orig` | `bool` | body | No | `True` | Use Orig |

**Request Body Content-Type:** `application/json`

**Response:** `MissionControlResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/mission/units/{unit}`

**Surface:** v1

**Summary:** One unit's state: position, loadout, navaids, waypoints and the pilot flying it.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `unit` | `string` | path | **Yes** | - | the unit's name in the mission. |

**Response:** `ActionResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/mission/unpause`

**Surface:** v1

**Summary:** Unpause the paused mission on a server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `MissionControlResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/mission/weather`

**Surface:** v1

**Summary:** The mission FILE's weather as a MizEdit preset document, not live weather — /servers/{server_name}/weather is the live read.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `mission` | `int \| string` | query | No | `''` | Mission |
| `original` | `bool` | query | No | `False` | Original |

**Response:** `MissionWeatherResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/missions`

**Surface:** v1

**Summary:** A server's configured missions, its rotation state and the 1-based active index.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `MissionListResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/missions`

**Surface:** v1

**Summary:** Upload a .miz mission to a server, replacing one of the same name.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `file` | `string \| None` | form | No | - | File |
| `filename` | `string \| None` | form | No | - | Filename |
| `load_after` | `bool \| None` | form | No | - | Load After |

**Request Body Content-Type:** `multipart/form-data`

---

### `POST` `/mission/upload`

**Surface:** legacy

**Summary:** Upload mission file

**Description:** Upload a .miz mission file to the server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Name of the server to upload the mission to |
| `file` | `string` | form | **Yes** | - | Mission file (.miz) |
| `filename` | `string` | form | **Yes** | - | Filename for the mission file (required) |
| `load_after` | `bool` | form | **Yes** | - | Load mission after upload (default: False) |

**Request Body Content-Type:** `multipart/form-data`

**Response:** `MissionUploadResponse`

#### Response Example

```json
{
  "message": "Mission 'Training Mission.miz' uploaded to server 'DCS Server'.",
  "status": "success"
}
```

---

## Airbase

### `GET` `/airbase`

**Surface:** legacy

**Summary:** Airbase Information

**Description:** Get information for a given airbase on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |
| `airbase_name` | `string` | query | **Yes** | - | Airbase Name |

**Response:** `AirbaseInfoResponse`

#### Response Example

```json
{
  "airbase": {
    "alt": 69.475785112923,
    "auto_capture": true,
    "channel": "...",
    "coalition": 2,
    "command": "getAirbase",
    "lat": 36.371269972814,
    "lng": 36.298090184913,
    "magVar": 5.6234159795293,
    "mgrs": "37 S BA 56617 27553",
    "name": "Airbase Name",
    "parking": [
      {
        "TO_AC": false,
        "Term_Index": 9,
        "Term_Index_0": -1,
        "Term_Type": 104,
        "fDistToRW": 1641.8400878906,
        "vTerminalPos": {
          "x": 147715.125,
          "y": 69.475784301758,
          "z": 38939.109375
        }
      }
    ],
    "position": {
      "x": 148653.765625,
      "y": 69.475784301758,
      "z": 40403.9453125
    },
    "radio_silent": true,
    "runways": [
      {
        "Name": 22,
        "course": 2.3682391643524,
        "length": 2759.2866210938,
        "position": {
          "x": 147687.484375,
          "y": 69.475784301758,
          "z": 39418.7421875
        },
        "width": 60
      }
    ],
    "server_name": "Server Name",
    "unlimited": {
      "aircraft": false,
      "liquids": true,
      "weapon": false
    },
    "warehouse": {
      "aircraft": {
        "A-10C_2": 1,
        "CH-47Fbl1": 1,
        "F-14B": 1,
        "OH58D": 1
      },
      "liquids": {
        "0": 324730.28125,
        "1": 500000,
        "2": 500000,
        "3": 500000
      },
      "weapon": {
        "weapons.bombs.BEER_BOMB": 50,
        "weapons.containers.LANTIRN": 1000,
        "weapons.droptanks.Spitfire_tank_1": 1000,
        "weapons.missiles.AGM_154": 50,
        "weapons.nurs.HYDRA_70_M151_M433": 100
      }
    }
  }
}
```

---

### `GET` `/airbase/atis`

**Surface:** legacy

**Summary:** Airbase ATIS

**Description:** Get ATIS information for an airbase on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |
| `airbase_name` | `string` | query | **Yes** | - | Airbase Name |

**Response:** `AirbaseAtisResponse`

#### Response Example

```json
{
  "active_runways": [
    "31L"
  ],
  "clouds": {
    "base": 8000,
    "density": 4,
    "thickness": 1000
  },
  "preset": {
    "detailNoiseMapSize": 9000,
    "layers": [
      {
        "altitudeMax": 3440,
        "altitudeMin": 2520,
        "coverage": 0.418,
        "coverageMapFactor": 0,
        "coverageMapUVOffsetX": 0,
        "coverageMapUVOffsetY": 0,
        "density": 0.506,
        "densityGrad": 1.2,
        "noiseBlur": 1.5,
        "noiseFreq": 2.088,
        "shapeFactor": 0,
        "tile": 4.336
      },
      {
        "altitudeMax": 8400,
        "altitudeMin": 7560,
        "coverage": 0.469,
        "coverageMapFactor": 0,
        "coverageMapUVOffsetX": 0,
        "coverageMapUVOffsetY": 0,
        "density": 0.572,
        "densityGrad": 1.466,
        "noiseBlur": 1.303,
        "noiseFreq": 1.857,
        "shapeFactor": 0.264,
        "tile": 2.992
      },
      {
        "altitudeMax": 10920,
        "altitudeMin": 10000,
        "coverage": 0,
        "coverageMapFactor": 0,
        "coverageMapUVOffsetX": 0,
        "coverageMapUVOffsetY": 0,
        "density": 0,
        "densityGrad": 0,
        "noiseBlur": 0.27,
        "noiseFreq": 2,
        "shapeFactor": 0,
        "tile": 1
      }
    ],
    "levelMap": "bazar/effects/clouds/cloudsMap01.png",
    "precipitationPower": -1,
    "presetAltMax": 2520,
    "presetAltMin": 1260,
    "readableName": "02 ##Two Layers Few and Scattered \nMETAR: FEW/SCT 8/10 SCT 23/24",
    "readableNameShort": "Light Scattered 2",
    "thumbnailName": "Bazar/Effects/Clouds/Thumbnails/cloud_2.png",
    "visibleInGUI": true
  },
  "qfe": {
    "pressureHPA": 1013.25,
    "pressureIN": 29.92,
    "pressureMM": 760.0
  },
  "qnh": {
    "pressureHPA": 1013.25,
    "pressureIN": 29.92,
    "pressureMM": 760.0
  },
  "temp": 15.5,
  "turbulence": "None",
  "visibility": 10000,
  "wind": {
    "dir": 270.0,
    "speed": 5.2
  }
}
```

---

### `POST` `/airbase/capture`

**Surface:** legacy

**Summary:** Airbase Information

**Description:** Capture the airbase.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | form | **Yes** | - | Server Name |
| `airbase_name` | `string` | form | **Yes** | - | Airbase Name |
| `coalition` | `int` | form | **Yes** | - | Coalition |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `AirbaseCaptureResponse`

#### Response Example

```json
{
  "airbase_name": "Airbase Name",
  "coalition": 0,
  "server_name": "Server Name"
}
```

---

### `GET` `/airbase/warehouse`

**Surface:** legacy

**Summary:** Airbase Warehouse

**Description:** Get warehouse information for an airbase on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |
| `airbase_name` | `string` | query | **Yes** | - | Airbase Name |

**Response:** `AirbaseWarehouseResponse`

#### Response Example

```json
{
  "unlimited": {
    "aircraft": false,
    "liquids": true,
    "weapon": false
  },
  "warehouse": {
    "aircraft": {
      "A6E": 100,
      "AH-64D_BLK_II": 5,
      "F-16C_50": 1
    },
    "liquids": {
      "0": 500000,
      "1": 500000,
      "2": 500000,
      "3": 500000
    },
    "weapon": {
      "weapons.bombs.GBU_38": 100,
      "weapons.containers.F-15E_AXQ-14_DATALINK": 100,
      "weapons.droptanks.FuelTank_350L": 100,
      "weapons.missiles.AGM_154": 100,
      "weapons.nurs.HYDRA_70_M151_M433": 100
    }
  }
}
```

---

### `POST` `/airbase/warehouse/item`

**Surface:** legacy

**Summary:** Set Quantity of an Airbase Warehouse Item

**Description:** Set warehouse item quantity for an airbase on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | form | **Yes** | - | Server Name |
| `airbase_name` | `string` | form | **Yes** | - | Airbase Name |
| `item` | `string` | form | **Yes** | - | Item |
| `value` | `int` | form | **Yes** | - | Value |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `AirbaseSetWarehouseItemResponse`

#### Response Example

```json
{
  "item": "weapons.bombs.GBU_38",
  "server_name": "Server Name",
  "value": 50
}
```

---

### `GET` `/airbases`

**Surface:** legacy

**Summary:** Airbases Listing

**Description:** Get a listing of all airbases on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |

**Response:** `AirbasesResponse`

#### Response Example

```json
{
  "airbases": [
    {
      "alt": 250.00025,
      "coalition": 1,
      "code": "ICAO",
      "dynamic": {
        "allowHotSpawn": false,
        "dynamicSpawnAvailable": true
      },
      "frequencyList": [
        [
          38950000,
          0
        ],
        [
          122200000,
          0
        ],
        [
          250500000,
          0
        ],
        [
          4025000,
          0
        ]
      ],
      "id": "Airbase_Name",
      "lat": 35.732306452624,
      "lng": 37.104127964423,
      "name": "Airbase Name",
      "position": {
        "x": 76048.957031,
        "y": 250.00025,
        "z": 111344.925781
      },
      "runwayList": [
        "09",
        "27"
      ],
      "rwy_heading": 274
    }
  ]
}
```

---

### `GET` `/api/v1/servers/{server_name}/airbases`

**Surface:** v1

**Summary:** Every airbase of the mission a server is running.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/airbases/{airbase_name}`

**Surface:** v1

**Summary:** One airbase's information, with its MGRS grid and magnetic variation.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `airbase_name` | `string` | path | **Yes** | - | the airbase's name in the mission. |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/airbases/{airbase_name}/atis`

**Surface:** v1

**Summary:** An airbase's ATIS: wind, pressure, clouds, visibility and the active runways.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `airbase_name` | `string` | path | **Yes** | - | the airbase's name in the mission. |

**Response:** `ActionResultEnvelope`

---

### `POST` `/api/v1/servers/{server_name}/airbases/{airbase_name}/capture`

**Surface:** v1

**Summary:** Capture an airbase for a coalition.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `airbase_name` | `string` | path | **Yes** | - | the airbase's name in the mission. |
| `coalition` | `int` | body | **Yes** | - | the coalition taking it — 0 neutral, 1 red, 2 blue. |

**Request Body Content-Type:** `application/json`

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/airbases/{airbase_name}/warehouse`

**Surface:** v1

**Summary:** An airbase's warehouse stock, with its unlimited flags.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `airbase_name` | `string` | path | **Yes** | - | the airbase's name in the mission. |

**Response:** `ActionResultEnvelope`

---

### `PUT` `/api/v1/servers/{server_name}/airbases/{airbase_name}/warehouse/{item}`

**Surface:** v1

**Summary:** Set one warehouse item's count on an airbase.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | the server whose running mission is asked. |
| `airbase_name` | `string` | path | **Yes** | - | the airbase's name in the mission. |
| `item` | `string` | path | **Yes** | - | the warehouse item's type name. |
| `value` | `int` | body | **Yes** | - | the count to set. |

**Request Body Content-Type:** `application/json`

**Response:** `ActionResultEnvelope`

---

## Statistics

### `GET` `/api/v1/leaderboard`

**Surface:** v1

**Summary:** The fleet's rankings: one metric per board, one bounded page at a time.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `metric` | `string` | query | No | `''` | Metric |
| `period` | `string` | query | No | `'all'` | Period |
| `sort` | `string` | query | No | `''` | Sort |
| `direction` | `string` | query | No | `''` | Direction |
| `server_name` | `string` | query | No | `''` | Server Name |
| `offset` | `int` | query | No | `0` | Offset |
| `limit` | `int` | query | No | `25` | Limit |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players`

**Surface:** v1

**Summary:** Find players by name, UCID or Discord link — one selector is required.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | query | No | `''` | Nick |
| `ucid` | `string` | query | No | `''` | Ucid |
| `discord_id` | `string` | query | No | `''` | Discord Id |
| `at` | `string` | query | No | `''` | At |
| `limit` | `int` | query | No | `25` | Limit |
| `offset` | `int` | query | No | `0` | Offset |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}`

**Surface:** v1

**Summary:** One player's profile and per-server break-down.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/credits`

**Surface:** v1

**Summary:** One player's credits in a campaign, with the squadrons' split of it.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `campaign` | `string` | query | No | `''` | Campaign |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/events`

**Surface:** v1

**Summary:** One player's rows of the combat log, in a time window.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `start_time` | `string` | query | No | `''` | Start Time |
| `end_time` | `string` | query | No | `''` | End Time |
| `event` | `string` | query | No | `''` | Event |
| `type` | `string` | query | No | `''` | Type |
| `limit` | `int` | query | No | `25` | Limit |
| `offset` | `int` | query | No | `0` | Offset |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/modules`

**Surface:** v1

**Summary:** One player's rows per airframe over a period.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `period` | `string` | query | No | `'all'` | Period |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/progress`

**Surface:** v1

**Summary:** One player's flights over time, with the return rate and K/D — over the fleet, not one server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `period` | `string` | query | No | `'quarter'` | Period |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/refuelings`

**Surface:** v1

**Summary:** One player's air-to-air refuellings per airframe and tanker.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `module` | `string` | query | No | `''` | Module |
| `tanker` | `string` | query | No | `''` | Tanker |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/server`

**Surface:** v1

**Summary:** The server one player is flying on right now.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/sorties`

**Surface:** v1

**Summary:** One player's completed sorties, newest first, reconstructed from the event stream.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `server_name` | `string` | query | No | `''` | Server Name |
| `start_time` | `string` | query | No | `''` | Start Time |
| `end_time` | `string` | query | No | `''` | End Time |
| `limit` | `int` | query | No | `25` | Limit |
| `offset` | `int` | query | No | `0` | Offset |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/squadrons`

**Surface:** v1

**Summary:** The squadrons one player is on.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/standing`

**Surface:** v1

**Summary:** Where one player stands in the fleet's K/D cohort, with the band cuts — over the fleet, not one server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `period` | `string` | query | No | `'quarter'` | Period |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/stats`

**Surface:** v1

**Summary:** One player's statistics over a period, over the fleet or one server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `period` | `string` | query | No | `'all'` | Period |
| `server_name` | `string` | query | No | `''` | Server Name |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/traps`

**Surface:** v1

**Summary:** One player's carrier passes, newest first, one page at a time.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `limit` | `int` | query | No | `25` | Limit |
| `offset` | `int` | query | No | `0` | Offset |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/players/{ucid}/traps/{trap_id}/image`

**Surface:** v1

**Summary:** The recorded image of one player's carrier pass.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `trap_id` | `int` | path | **Yes** | - | Trap Id |

---

### `GET` `/api/v1/players/{ucid}/weapons`

**Surface:** v1

**Summary:** One player's weapon employment and PK over a period.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `period` | `string` | query | No | `'all'` | Period |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/squadrons`

**Surface:** v1

**Summary:** Every squadron with its figures, its command posts and its roster size.

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/squadrons/{squadron_id}`

**Surface:** v1

**Summary:** One squadron: its standing and its roster.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `squadron_id` | `string` | path | **Yes** | - | Squadron Id |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/squadrons/{squadron_id}/credits`

**Surface:** v1

**Summary:** One squadron's credit split in a campaign.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `squadron_id` | `string` | path | **Yes** | - | Squadron Id |
| `campaign` | `string` | query | No | `''` | Campaign |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/squadrons/{squadron_id}/members`

**Surface:** v1

**Summary:** One squadron's roster.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `squadron_id` | `any` | path | **Yes** | - | Squadron Id |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/stats`

**Surface:** v1

**Summary:** The community's headline figures over the fleet or one server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | No | `''` | Server Name |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/stats/activity`

**Surface:** v1

**Summary:** Playtime, pilots and sorties per ISO week over the fleet or one server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | No | `''` | Server Name |
| `window` | `string` | query | No | `'30d'` | Window |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/stats/aircraft`

**Surface:** v1

**Summary:** The most-flown airframes of the fleet or one server, by playtime.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | No | `''` | Server Name |
| `limit` | `int` | query | No | `5` | Limit |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/stats/carriers`

**Surface:** v1

**Summary:** The carrier board: every pilot's record and one column per pass.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | No | `''` | Server Name |
| `airframe` | `string` | query | No | `''` | Airframe |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/stats/carriers/{ucid}`

**Surface:** v1

**Summary:** One pilot's carrier record, one page of passes at a time.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | path | **Yes** | - | Ucid |
| `server_name` | `string` | query | No | `''` | Server Name |
| `offset` | `int` | query | No | `0` | Offset |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/stats/hours`

**Surface:** v1

**Summary:** Flight time by UTC hour of day and by ISO weekday.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | No | `''` | Server Name |

**Response:** `ActionResultEnvelope`

---

### `GET` `/events`

**Surface:** legacy

**Summary:** Mission Events

**Description:** Get mission events for players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | query | **Yes** | - | Ucid |
| `start_time` | `datetime` | query | **Yes** | - | Start Time |
| `end_time` | `datetime` | query | **Yes** | - | End Time |
| `event` | `string \| None` | query | No | - | Event |
| `init_type` | `string \| None` | query | No | - | Init Type |
| `offset` | `int \| None` | query | No | `0` | Offset |
| `limit` | `int \| None` | query | No | `10` | Limit |

**Response:** `list[EventEntry]`

#### Response Example

```json
[
  {
    "comment": "First kill of the day!",
    "event": "S_EVENT_KILL",
    "init_cat": "Airplanes",
    "init_id": "aabbccddeeffgghhiiffkk1234567890",
    "init_side": 2,
    "init_type": "FA-18C_hornet",
    "mission_id": 1,
    "place": "Over the Caucasus",
    "target_cat": "Airplanes",
    "target_id": "11223344556677889900aabbccddeeff",
    "target_side": 1,
    "target_type": "MiG-29A",
    "time": "2025-08-07T12:00:00",
    "weapon": "AIM-120C"
  }
]
```

---

### `POST` `/greenieboard`

**Surface:** legacy

**Summary:** GreenieBoard

**Description:** Get a greenieboard

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `date` | `string \| None` | form | No | - | Date |
| `server_name` | `string \| None` | form | No | - | Server Name |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `GreenieboardResponse`

#### Response Example

```json
{
  "players": [
    {
      "nick": "Player1",
      "traps": [
        {
          "comment": "Good pass",
          "grade": "OK",
          "id": 1,
          "night": false,
          "place": "CVN-73",
          "points": 100,
          "time": "2025-08-07T12:00:00",
          "trapcase": 3,
          "unit_type": "F/A-18C",
          "wire": 3
        }
      ]
    }
  ]
}
```

---

### `GET` `/highscore`

**Surface:** legacy

**Summary:** Highscore

**Description:** Get highscore statistics for players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | No | - | Server Name |
| `period` | `string` | query | No | `'all'` | Period |
| `limit` | `int` | query | No | `10` | Limit |

**Response:** `Highscore`

#### Response Example

```json
{
  "Air Defence": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 12.0
    }
  ],
  "Air Targets": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 42.0
    }
  ],
  "Ground Targets": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 55.0
    }
  ],
  "KD-Ratio": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 3.5
    }
  ],
  "Most Efficient Killers": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 15.2
    }
  ],
  "Most Wasteful Pilots": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 1.1
    }
  ],
  "PvP-KD-Ratio": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 2.5
    }
  ],
  "Ships": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 3.0
    }
  ],
  "playtime": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "playtime": 3600
    }
  ]
}
```

---

### `GET` `/leaderboard`

**Surface:** legacy

**Summary:** Leaderboard

**Description:** Get leaderbord information

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `what` | `string` | query | **Yes** | - | What |
| `order` | `string` | query | No | `'desc'` | Order |
| `query` | `string \| None` | query | No | - | Query |
| `limit` | `int \| None` | query | No | `10` | Limit |
| `offset` | `int \| None` | query | No | `0` | Offset |
| `server_name` | `string \| None` | query | No | - | Server Name |

**Response:** `LeaderBoard`

#### Response Example

```json
{
  "items": [
    {
      "credits": 1500,
      "date": "2025-01-01T00:00:00",
      "deaths": 2,
      "deaths_pvp": 0,
      "kdr": 5.0,
      "kdr_pvp": 5.0,
      "kills": 10,
      "kills_pvp": 5,
      "nick": "Special K",
      "playtime": 7200,
      "row_num": 1
    }
  ],
  "offset": 0,
  "total_count": 1
}
```

---

### `POST` `/modulestats`

**Surface:** legacy

**Summary:** Module Statistics

**Description:** Get module statistics

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | form | **Yes** | - | Nick |
| `date` | `string \| None` | form | No | - | Date |
| `server_name` | `string \| None` | form | No | - | Server Name |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `list[ModuleStats]`

#### Response Example

```json
[
  {
    "deaths": 10,
    "kdr": 3.0,
    "kills": 30,
    "module": "F/A-18C",
    "playtime": 3600
  }
]
```

---

### `POST` `/player_info`

**Surface:** legacy

**Summary:** Player Information

**Description:** Get player information

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | form | **Yes** | - | Nick |
| `date` | `string \| None` | form | No | - | Date |
| `server_name` | `string \| None` | form | No | - | Server Name |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `PlayerInfo`

#### Response Example

```json
{
  "credits": {
    "badge": "https://example.com/rookie_badge.png",
    "credits": 1500.0,
    "id": 1,
    "name": "Summer Campaign 2025",
    "rank": "Rookie"
  },
  "current_server": "DCS Server",
  "last_session": {
    "crashes": 0,
    "deaths": 2,
    "deaths_ground": 0,
    "deaths_helicopters": 0,
    "deaths_planes": 1,
    "deaths_pvp": 1,
    "deaths_sams": 1,
    "deaths_ships": 0,
    "ejections": 0,
    "kdr": 5.0,
    "kdrByModule": [
      {
        "kdr": 5.0,
        "module": "F/A-18C"
      }
    ],
    "kdr_pvp": 5.0,
    "kills": 10,
    "killsByModule": [
      {
        "kills": 10,
        "module": "F/A-18C"
      }
    ],
    "kills_ground": 3,
    "kills_helicopters": 1,
    "kills_planes": 4,
    "kills_pvp": 5,
    "kills_sams": 2,
    "kills_ships": 0,
    "landings": 3,
    "playtime": 3600,
    "takeoffs": 3,
    "teamkills": 0
  },
  "module_stats": [
    {
      "deaths": 10,
      "kdr": 3.0,
      "kills": 30,
      "module": "F/A-18C",
      "playtime": 3600
    }
  ],
  "overall": {
    "crashes": 22,
    "deaths": 30,
    "deaths_ground": 3,
    "deaths_helicopters": 3,
    "deaths_planes": 15,
    "deaths_pvp": 25,
    "deaths_sams": 8,
    "deaths_ships": 1,
    "ejections": 8,
    "kdr": 5.0,
    "kdrByModule": [
      {
        "kdr": 3.5,
        "module": "F/A-18C"
      }
    ],
    "kdr_pvp": 3.2,
    "kills": 150,
    "killsByModule": [
      {
        "kills": 50,
        "module": "F/A-18C"
      }
    ],
    "kills_ground": 50,
    "kills_helicopters": 15,
    "kills_planes": 60,
    "kills_pvp": 80,
    "kills_sams": 20,
    "kills_ships": 5,
    "landings": 270,
    "playtime": 7200,
    "takeoffs": 300,
    "teamkills": 1
  },
  "squadrons": [
    {
      "image_url": "https://example.com/squadron-logo.png",
      "name": "Red Devils"
    }
  ]
}
```

---

### `GET` `/refuelings`

**Surface:** legacy

**Summary:** Refueling Stats

**Description:** Get refueling stats for players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `ucid` | `string` | query | **Yes** | - | Ucid |
| `module` | `string \| None` | query | No | - | Module |
| `tanker` | `string \| None` | query | No | - | Tanker |
| `start_time` | `datetime \| None` | query | No | - | Start Time |
| `end_time` | `datetime \| None` | query | No | - | End Time |

**Response:** `list[RefuelingEntry]`

#### Response Example

```json
[
  {
    "avg_fuel": 1700.0,
    "avg_time": 30.5,
    "completed_transfers": 4,
    "fuel_taken": 8500,
    "module": "F-16C_50",
    "refuelings": 5,
    "tanker": "KC-135"
  }
]
```

---

### `POST` `/stats`

**Surface:** legacy

**Summary:** Player Statistics

**Description:** Get player statistics

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | form | **Yes** | - | Nick |
| `date` | `string \| None` | form | No | - | Date |
| `server_name` | `string \| None` | form | No | - | Server Name |
| `last_session` | `bool \| None` | form | No | `False` | Last Session |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `PlayerStats`

#### Response Example

```json
{
  "crashes": 15,
  "deaths": 20,
  "deaths_ground": 2,
  "deaths_helicopters": 2,
  "deaths_planes": 10,
  "deaths_pvp": 20,
  "deaths_sams": 5,
  "deaths_ships": 1,
  "ejections": 5,
  "kdr": 2.5,
  "kdrByModule": [
    {
      "kdr": 2.5,
      "module": "F/A-18C"
    }
  ],
  "kdr_pvp": 2.5,
  "kills": 100,
  "killsByModule": [
    {
      "kills": 30,
      "module": "F/A-18C"
    }
  ],
  "kills_ground": 30,
  "kills_helicopters": 10,
  "kills_planes": 40,
  "kills_pvp": 50,
  "kills_sams": 15,
  "kills_ships": 5,
  "landings": 180,
  "playtime": 3600,
  "takeoffs": 200,
  "teamkills": 2
}
```

---

### `GET` `/topkdr`

**Surface:** legacy

**Summary:** Top KDR

**Description:** Get top KDR statistics for players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `limit` | `int` | query | No | `10` | Limit |
| `offset` | `int` | query | No | `0` | Offset |
| `server_name` | `string` | query | No | - | Server Name |

**Response:** `list[TopKill]`

#### Response Example

```json
[
  {
    "credits": 1500,
    "date": "2025-01-01T00:00:00",
    "deaths": 2,
    "deaths_pvp": 0,
    "kdr": 5.0,
    "kdr_pvp": 5.0,
    "kills": 10,
    "kills_pvp": 5,
    "nick": "Special K",
    "playtime": 7200,
    "row_num": 1
  }
]
```

---

### `GET` `/topkills`

**Surface:** legacy

**Summary:** Top Kills

**Description:** Get top kills statistics for players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `limit` | `int` | query | No | `10` | Limit |
| `offset` | `int` | query | No | `0` | Offset |
| `server_name` | `string` | query | No | - | Server Name |

**Response:** `list[TopKill]`

#### Response Example

```json
[
  {
    "credits": 1500,
    "date": "2025-01-01T00:00:00",
    "deaths": 2,
    "deaths_pvp": 0,
    "kdr": 5.0,
    "kdr_pvp": 5.0,
    "kills": 10,
    "kills_pvp": 5,
    "nick": "Special K",
    "playtime": 7200,
    "row_num": 1
  }
]
```

---

### `POST` `/traps`

**Surface:** legacy

**Summary:** Carrier Traps

**Description:** Get traps for players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | form | **Yes** | - | Nick |
| `date` | `string \| None` | form | No | - | Date |
| `limit` | `int \| None` | form | No | `10` | Limit |
| `offset` | `int \| None` | form | No | `0` | Offset |
| `server_name` | `string \| None` | form | No | - | Server Name |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `list[TrapEntry]`

#### Response Example

```json
[
  {
    "comment": "Good pass",
    "grade": "OK",
    "id": 1,
    "landingdist": -86,
    "night": false,
    "place": "CVN-73",
    "points": 100,
    "tgroove": 15.7,
    "time": "2025-08-07T12:00:00",
    "trapcase": 3,
    "trapdata": {
      "Alt": [
        185.0,
        165.0,
        145.0,
        125.0,
        105.0
      ],
      "AoA": [
        8.1,
        8.0,
        8.2,
        8.3,
        8.1
      ],
      "X": [
        1200.0,
        1100.0,
        1000.0,
        900.0,
        800.0
      ],
      "Z": [
        -12.5,
        -10.8,
        -8.3,
        -5.2,
        -2.1
      ]
    },
    "unit_type": "F/A-18C",
    "wind": 25,
    "wire": 3
  }
]
```

---

### `GET` `/traps/img`

**Surface:** legacy

**Summary:** Carrier Trap Image

**Description:** Get trap image for a player

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `trap_id` | `int` | query | **Yes** | - | Trap Id |

**Response:** `bytes`

---

### `GET` `/trueskill`

**Surface:** legacy

**Summary:** TrueSkill:tm:

**Description:** Get TrueSkill:tm: statistics for players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `limit` | `int` | query | No | `10` | Limit |
| `offset` | `int` | query | No | `0` | Offset |
| `server_name` | `string` | query | No | - | Server Name |

**Response:** `list[Trueskill]`

#### Response Example

```json
[
  {
    "TrueSkill": 18.6,
    "date": "2025-01-01T00:00:00",
    "deaths_pvp": 2,
    "kills_pvp": 10,
    "nick": "Special K"
  }
]
```

---

### `POST` `/weaponpk`

**Surface:** legacy

**Summary:** Weapon PK

**Description:** Get PK statistics for all weapons of a specific players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | form | **Yes** | - | Nick |
| `date` | `string \| None` | form | No | - | Date |
| `server_name` | `string \| None` | form | No | - | Server Name |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `list[WeaponPK]`

#### Response Example

```json
[
  {
    "hits": 10,
    "pk": 0.5,
    "shots": 20,
    "weapon": "AIM-120C"
  }
]
```

---

## Replays

### `GET` `/api/v1/replays`

**Surface:** v1

**Summary:** One page of the replay index, newest first.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `pilot` | `string` | query | No | `''` | Pilot |
| `server_name` | `string` | query | No | `''` | Server Name |
| `date_from` | `string` | query | No | `''` | Date From |
| `date_to` | `string` | query | No | `''` | Date To |
| `offset` | `int` | query | No | `0` | Offset |
| `limit` | `int` | query | No | `25` | Limit |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/replays/pilots`

**Surface:** v1

**Summary:** Pilot names the recordings carry, for the index's filter.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `query` | `string` | query | No | `''` | Query |
| `limit` | `int` | query | No | `25` | Limit |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/replays/{recording_id}`

**Surface:** v1

**Summary:** One recording and the aircraft it carries.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `recording_id` | `string` | path | **Yes** | - | Recording Id |

**Response:** `ActionResultEnvelope`

---

### `GET` `/api/v1/replays/{recording_id}/download`

**Surface:** v1

**Summary:** One recording's file, or one flight trimmed out of it.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `recording_id` | `string` | path | **Yes** | - | Recording Id |
| `flight` | `string` | query | No | `''` | Flight |

---

## Logs

### `GET` `/api/v1/nodes/{node_name}/logs`

**Surface:** v1

**Summary:** The bot log files of one node, newest first.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `node_name` | `string` | path | **Yes** | - | Node Name |

**Response:** `LogFileListResultEnvelope`

---

### `GET` `/api/v1/nodes/{node_name}/logs/{file}`

**Surface:** v1

**Summary:** The entries of one bot log file of a node, filtered, bounded and resumable.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `node_name` | `string` | path | **Yes** | - | Node Name |
| `file` | `string` | path | **Yes** | - | a file NAME the listing of the node's log directory carries. |
| `contains` | `list[string] \| None` | query | No | - | every term must appear in an entry (case-insensitive); repeat the parameter. |
| `level` | `string \| None` | query | No | - | the minimum level word to keep (debug, info, warning, error, critical). |
| `since` | `string \| None` | query | No | - | keep entries from this moment on — ISO 8601, or an age like 30m, 2h, 1d. |
| `until` | `string \| None` | query | No | - | keep entries up to this moment, same forms as since. |
| `lines` | `int` | query | No | `200` | how many entries to return, 1 to 2000 (default 200). |
| `tail` | `bool` | query | No | `True` | read the newest entries first (default) rather than from the start of the file. |
| `cursor` | `string \| None` | query | No | - | the opaque cursor a previous read returned; answers only what was written since. |

**Response:** `LogReadResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/logs`

**Surface:** v1

**Summary:** The DCS log files of one server, newest first.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |

**Response:** `LogFileListResultEnvelope`

---

### `GET` `/api/v1/servers/{server_name}/logs/{file}`

**Surface:** v1

**Summary:** The entries of one DCS log file of a server, filtered, bounded and resumable.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | path | **Yes** | - | Server Name |
| `file` | `string` | path | **Yes** | - | a file NAME the listing of the server's log directory carries. |
| `contains` | `list[string] \| None` | query | No | - | every term must appear in an entry (case-insensitive); repeat the parameter. |
| `level` | `string \| None` | query | No | - | the minimum level word to keep (debug, info, warning, error, critical). |
| `since` | `string \| None` | query | No | - | keep entries from this moment on — ISO 8601, or an age like 30m, 2h, 1d. |
| `until` | `string \| None` | query | No | - | keep entries up to this moment, same forms as since. |
| `lines` | `int` | query | No | `200` | how many entries to return, 1 to 2000 (default 200). |
| `tail` | `bool` | query | No | `True` | read the newest entries first (default) rather than from the start of the file. |
| `cursor` | `string \| None` | query | No | - | the opaque cursor a previous read returned; answers only what was written since. |

**Response:** `LogReadResultEnvelope`

---

## Utilities

### `GET` `/api/v1/utilities/coordinates`

**Surface:** v1

**Summary:** One coordinate in every form the bot produces, measured in a running server's own DCS.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `value` | `string` | query | No | `''` | the coordinate to convert: decimal degrees, DMS, DDM, MGRS or a DCS metres pair. |
| `server` | `string` | query | No | `''` | the server whose DCS measures the metres; empty uses the first server running. |

**Response:** `CoordinateResultEnvelope`

---

### `GET` `/convertCoordinates`

**Surface:** legacy

**Summary:** Converts the provided coordinate into multiple formats.

**Description:** Convert provided coordinate string into other formats.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |
| `coordinates` | `string` | query | **Yes** | - | Coordinates |

**Response:** `ConvertCoordinates`

#### Response Example

```json
{
  "ddm": "N35°24.33333 E35°56.93333",
  "dms": "N 35°24'20.00\" E 035°56'56.00\"",
  "latlon": "35.40556, 35.94889",
  "meters": {
    "x": 42430,
    "y": 5719
  },
  "mgrs": "36S YE 67795 22013"
}
```

---

### `GET` `/mission/bullseyes`

**Surface:** legacy

**Summary:** Mission Bullseyes

**Description:** Get the bullseye coordinates for blue and red coalitions in the current mission.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Name of the server |

**Response:** `MissionBullseyesResponse`

#### Response Example

```json
{
  "bullseyes": [
    {
      "coalition": "blue",
      "lat": 36.12345,
      "lng": 36.54321
    },
    {
      "coalition": "red",
      "lat": 35.98765,
      "lng": 35.45678
    }
  ]
}
```

---

### `GET` `/mission/drawings`

**Surface:** legacy

**Summary:** Mission Drawings

**Description:** Get mission drawing objects grouped by drawing layer.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Name of the server |

**Response:** `MissionDrawingsResponse`

#### Response Example

```json
{
  "drawings": {
    "Layer 1": [
      {
        "location": {
          "lat": 36.12345,
          "lng": 36.54321
        },
        "name": "AO Boundary",
        "points": [
          {
            "lat": 36.1,
            "lng": 36.5
          },
          {
            "lat": 36.2,
            "lng": 36.6
          }
        ],
        "primitiveType": "Line",
        "text": null
      }
    ]
  }
}
```

---

### `GET` `/mission/group`

**Surface:** legacy

**Summary:** Mission Group

**Description:** Get details for a single group in the current mission.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Name of the server |
| `coalition` | `string` | query | **Yes** | - | Coalition ('blue', 'red', 'neutral') |
| `group_name` | `string` | query | **Yes** | - | Name of the group to retrieve details for |
| `group_type` | `string \| None` | query | No | - | Optional category of the group ('plane', 'helicopter', 'vehicle', 'ship', 'static') |

**Response:** `MissionGroupResponse`

#### Response Example

```json
{
  "coalition": "blue",
  "country": "USA",
  "frequency": 251.0,
  "group_id": 1,
  "group_type": "plane",
  "hidden": false,
  "modulation": 0,
  "name": "Enfield 1",
  "start_time": 0.0,
  "task": "CAP",
  "uncontrolled": false,
  "unit_count": 1,
  "units": [
    {
      "alt": 5000.0,
      "callsign": "Enfield 1-1",
      "heading": 1.57,
      "lat": 35.12345,
      "livery_id": "16th FS",
      "lon": 36.54321,
      "name": "Enfield 1-1",
      "onboard_num": "010",
      "skill": "High",
      "speed": 220.0,
      "type": "F-16C_50",
      "unit_id": 1,
      "x": 42430.0,
      "y": 5719.0
    }
  ],
  "waypoints": [
    {
      "action": "Turning Point",
      "alt": 5000.0,
      "eta": 0.0,
      "lat": 35.12345,
      "lon": 36.54321,
      "name": "WP 1",
      "speed": 220.0,
      "type": "Turning Point",
      "x": 42430.0,
      "y": 5719.0
    }
  ]
}
```

---

### `GET` `/mission/group/waypoints`

**Surface:** legacy

**Summary:** Group Waypoints

**Description:** Get the lat/lon waypoints for a named group in the current mission.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Name of the server |
| `group_name` | `string` | query | **Yes** | - | Name of the group to retrieve waypoints for |
| `group_type` | `string` | query | **Yes** | - | Category of the group |

**Response:** `GroupWaypointsResponse`

#### Response Example

```json
{
  "group_name": "Tanker-1",
  "group_type": "plane",
  "waypoints": {
    "wp1": {
      "lat": 36.00001,
      "lon": 36.00001
    },
    "wp2": {
      "lat": 36.5,
      "lon": 36.5
    }
  }
}
```

---

### `GET` `/mission/groups`

**Surface:** legacy

**Summary:** Mission Groups

**Description:** Get all groups in the currently running mission for a coalition.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Name of the server |
| `coalition` | `string` | query | **Yes** | - | Coalition ('blue', 'red', 'neutral') |
| `group_type` | `string \| None` | query | No | - | Optional category to filter groups by ('plane', 'helicopter', 'vehicle', 'ship', 'static') |

**Response:** `MissionGroupsResponse`

#### Response Example

```json
{
  "groups": [
    {
      "group_type": "plane",
      "name": "Enfield 1",
      "task": "CAP",
      "unit_count": 1
    }
  ]
}
```

---

### `GET` `/mission/unit`

**Surface:** legacy

**Summary:** Mission Unit

**Description:** Get mission unit data including current position, loadout, navaids, and waypoints.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Name of the server |
| `unit_name` | `string` | query | **Yes** | - | Name of the unit to retrieve |

**Response:** `MissionUnitResponse`

#### Response Example

```json
{
  "current_location": {
    "alt": 58.6,
    "lat": 13.58402,
    "lon": 144.93082
  },
  "fuel_percentage": 0.85,
  "group_name": "Andersen AFB Group",
  "icls": {
    "active": false,
    "channel": null,
    "modeChannel": null
  },
  "in_air": false,
  "life": 100.0,
  "loadout": {
    "AIM-120C": {
      "count": 2,
      "displayName": "AIM-120C AMRAAM"
    }
  },
  "player_name": "PilotNick",
  "speed": 0.0,
  "tacan": {
    "active": true,
    "channel": 67,
    "modeChannel": "X"
  },
  "type": "FA-18C_hornet",
  "unit_name": "Andersen AFB_F/A-18C Lot 20_0-1",
  "waypoints": [
    {
      "alt": 3000.0,
      "lat": 13.6,
      "lng": 145.0,
      "speed": 180.0
    }
  ]
}
```

---

## Credits

### `POST` `/credits`

**Surface:** legacy

**Summary:** Campaign Credits

**Description:** Get campaign credits for players

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `nick` | `string` | form | **Yes** | - | Nick |
| `date` | `string \| None` | form | No | - | Date |
| `campaign` | `string \| None` | form | No | - | Campaign |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `CampaignCredits`

#### Response Example

```json
{
  "badge": "https://example.com/rookie_badge.png",
  "credits": 1500.0,
  "id": 1,
  "name": "Summer Campaign 2025",
  "rank": "Rookie"
}
```

---

### `POST` `/squadron_credits`

**Surface:** legacy

**Summary:** Squadron Credits

**Description:** Squadron campaign credits

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `name` | `string` | form | **Yes** | - | Name |
| `campaign` | `string` | form | No | - | Campaign |

**Request Body Content-Type:** `application/x-www-form-urlencoded`

**Response:** `SquadronCampaignCredit`

#### Response Example

```json
{
  "campaign": "Summer Campaign 2025",
  "credits": 1500.0
}
```

---

## Instance Control

### `POST` `/instance/restart`

**Surface:** legacy

**Summary:** Restart a server instance.

**Description:** Restart a server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |

**Response:** `ServerRestartResponse`

#### Response Example

```json
{
  "message": "Server 'DCS Server' restarted.",
  "status": "success"
}
```

---

### `POST` `/instance/shutdown`

**Surface:** legacy

**Summary:** Shut down a server instance.

**Description:** Shut a server down (terminates the DCS process).

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |
| `force` | `bool` | query | No | `False` | Kill the DCS process instead of a graceful shutdown (a shutdown deferred by when_empty is always graceful) |
| `maintenance` | `bool` | query | No | `True` | Set the maintenance flag, so the Scheduler does not start the server again |
| `when_empty` | `bool` | query | No | `False` | If players are connected, shut down once the server is empty |

**Response:** `ServerShutdownResponse`

#### Response Example

```json
{
  "message": "Server 'DCS Server' shut down.",
  "status": "success"
}
```

---

### `POST` `/instance/start`

**Surface:** legacy

**Summary:** Start a server instance.

**Description:** Start a server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |

**Response:** `ServerStartResponse`

#### Response Example

```json
{
  "message": "Server 'DCS Server' started.",
  "status": "success"
}
```

---

### `POST` `/instance/stop`

**Surface:** legacy

**Summary:** Stop a server instance.

**Description:** Stop a server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |

**Response:** `ServerStopResponse`

#### Response Example

```json
{
  "message": "Server 'DCS Server' stopped.",
  "status": "success"
}
```

---

## Node Control

### `POST` `/node/restart`

**Surface:** legacy

**Summary:** Restart a node.

**Description:** Restart a node, or all nodes. The bot reloads its configuration.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `node_name` | `string \| None` | query | No | - | Node to restart (default: all nodes) |
| `force` | `bool` | query | No | `False` | Restart even while a DCS update is running |

**Response:** `NodeRestartResponse`

#### Response Example

```json
{
  "message": "Node(s) node1 restarting.",
  "nodes": [
    "node1"
  ],
  "status": "success"
}
```

---

## Mission Control

### `POST` `/instance/mission/load`

**Surface:** legacy

**Summary:** Load mission for a server instance.

**Description:** Load a mission on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |
| `mission_name` | `string` | query | **Yes** | - | Mission Name |

**Response:** `MissionLoadResponse`

#### Response Example

```json
{
  "message": "Mission 'Training Mission.miz' loaded on server 'DCS Server'.",
  "status": "success"
}
```

---

### `POST` `/instance/mission/pause`

**Surface:** legacy

**Summary:** Pause mission for a server instance.

**Description:** Pause the mission on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |

**Response:** `MissionPauseResponse`

#### Response Example

```json
{
  "message": "Mission on server 'DCS Server' paused.",
  "status": "success"
}
```

---

### `POST` `/instance/mission/restart`

**Surface:** legacy

**Summary:** Restart mission for a server instance.

**Description:** Restart the mission on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |
| `run_extensions` | `bool` | query | No | `False` | Run the extensions (MizEdit, RealWeather, ...) on the mission |
| `use_orig` | `bool` | query | No | `True` | Start from the original mission (.orig) |
| `when_empty` | `bool` | query | No | `False` | If players are connected, restart once the server is empty |

**Response:** `MissionRestartResponse`

#### Response Example

```json
{
  "message": "Mission on server 'DCS Server' restarted.",
  "status": "success"
}
```

---

### `POST` `/instance/mission/unpause`

**Surface:** legacy

**Summary:** Unpause mission for a server instance.

**Description:** Unpause the mission on a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |

**Response:** `MissionUnpauseResponse`

#### Response Example

```json
{
  "message": "Mission on server 'DCS Server' resumed.",
  "status": "success"
}
```

---

### `GET` `/instance/missions`

**Surface:** legacy

**Summary:** Mission listing for a server instance.

**Description:** Return all missions for a given server.

#### Parameters

| Name | Type | In | Required | Default | Description |
|------|------|----|----------|---------|-------------|
| `server_name` | `string` | query | **Yes** | - | Server Name |

**Response:** `MissionsResponse`

#### Response Example

```json
{
  "count": 2,
  "missions": [
    {
      "installed": true,
      "name": "Training Mission",
      "path": "Training Mission.miz"
    },
    {
      "installed": false,
      "name": "Combat Scenario",
      "path": "scenarios/Combat Scenario.miz"
    }
  ]
}
```

---

## Schema Models Reference

The data structures the response models are built from:

### `Airbase`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `alt` | `float` | **Yes** | Alt |
| `code` | `string \| None` | No | Code |
| `id` | `string \| None` | No | Id |
| `lat` | `float` | **Yes** | Lat |
| `rwy_heading` | `int \| None` | No | Rwy Heading |
| `lng` | `float` | **Yes** | Lng |
| `name` | `string` | **Yes** | Name |
| `position` | `Position` | **Yes** | - |
| `frequencyList` | `list[list[int]] \| list[tuple[int, int]] \| object \| None` | No | Frequencylist |
| `dynamic` | `Dynamic` | **Yes** | - |
| `runwayList` | `list[string] \| object \| None` | No | Runwaylist |
| `coalition` | `string \| int \| None` | No | Coalition |

#### Example

```json
{
  "alt": 250.0,
  "coalition": 2,
  "code": "UGSB",
  "dynamic": {
    "allowHotSpawn": false,
    "dynamicSpawnAvailable": true
  },
  "frequencyList": [
    [
      131000000,
      0
    ],
    [
      260000000,
      0
    ]
  ],
  "id": "Batumi",
  "lat": 41.6166,
  "lng": 41.6,
  "name": "Batumi",
  "position": {
    "x": 76048.95,
    "y": 250.0,
    "z": 111344.92
  },
  "runwayList": [
    "13",
    "31"
  ],
  "rwy_heading": 126
}
```

### `AirbaseAtisResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `temp` | `float` | **Yes** | Temperature in Celsius |
| `qfe` | `PressureInfo \| object` | **Yes** | QFE pressure |
| `qnh` | `PressureInfo \| object` | **Yes** | QNH pressure |
| `turbulence` | `float \| None` | No | Turbulence in kts |
| `wind` | `WindInfo \| object` | **Yes** | Wind conditions in kts |
| `preset` | `object \| None` | No | Weather preset |
| `clouds` | `object \| None` | No | Cloud cover information |
| `visibility` | `int \| None` | No | Visibility in m |
| `active_runways` | `list[any] \| None` | No | Active Runways |

#### Example

```json
{
  "active_runways": [
    "31L"
  ],
  "clouds": {
    "base": 8000,
    "density": 4,
    "thickness": 1000
  },
  "preset": {
    "detailNoiseMapSize": 9000,
    "layers": [
      {
        "altitudeMax": 3440,
        "altitudeMin": 2520,
        "coverage": 0.418,
        "coverageMapFactor": 0,
        "coverageMapUVOffsetX": 0,
        "coverageMapUVOffsetY": 0,
        "density": 0.506,
        "densityGrad": 1.2,
        "noiseBlur": 1.5,
        "noiseFreq": 2.088,
        "shapeFactor": 0,
        "tile": 4.336
      },
      {
        "altitudeMax": 8400,
        "altitudeMin": 7560,
        "coverage": 0.469,
        "coverageMapFactor": 0,
        "coverageMapUVOffsetX": 0,
        "coverageMapUVOffsetY": 0,
        "density": 0.572,
        "densityGrad": 1.466,
        "noiseBlur": 1.303,
        "noiseFreq": 1.857,
        "shapeFactor": 0.264,
        "tile": 2.992
      },
      {
        "altitudeMax": 10920,
        "altitudeMin": 10000,
        "coverage": 0,
        "coverageMapFactor": 0,
        "coverageMapUVOffsetX": 0,
        "coverageMapUVOffsetY": 0,
        "density": 0,
        "densityGrad": 0,
        "noiseBlur": 0.27,
        "noiseFreq": 2,
        "shapeFactor": 0,
        "tile": 1
      }
    ],
    "levelMap": "bazar/effects/clouds/cloudsMap01.png",
    "precipitationPower": -1,
    "presetAltMax": 2520,
    "presetAltMin": 1260,
    "readableName": "02 ##Two Layers Few and Scattered \nMETAR: FEW/SCT 8/10 SCT 23/24",
    "readableNameShort": "Light Scattered 2",
    "thumbnailName": "Bazar/Effects/Clouds/Thumbnails/cloud_2.png",
    "visibleInGUI": true
  },
  "qfe": {
    "pressureHPA": 1013.25,
    "pressureIN": 29.92,
    "pressureMM": 760.0
  },
  "qnh": {
    "pressureHPA": 1013.25,
    "pressureIN": 29.92,
    "pressureMM": 760.0
  },
  "temp": 15.5,
  "turbulence": "None",
  "visibility": 10000,
  "wind": {
    "dir": 270.0,
    "speed": 5.2
  }
}
```

### `AirbaseCaptureResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `server_name` | `string` | **Yes** | Server name |
| `airbase_name` | `string` | **Yes** | Airbase name |
| `coalition` | `int` | **Yes** | Coalition capturing the airbase |

#### Example

```json
{
  "airbase_name": "Airbase Name",
  "coalition": 0,
  "server_name": "Server Name"
}
```

### `AirbaseInfoResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `airbase` | `object` | **Yes** | Airbase data |

#### Example

```json
{
  "airbase": {
    "alt": 69.475785112923,
    "auto_capture": true,
    "channel": "...",
    "coalition": 2,
    "command": "getAirbase",
    "lat": 36.371269972814,
    "lng": 36.298090184913,
    "magVar": 5.6234159795293,
    "mgrs": "37 S BA 56617 27553",
    "name": "Airbase Name",
    "parking": [
      {
        "TO_AC": false,
        "Term_Index": 9,
        "Term_Index_0": -1,
        "Term_Type": 104,
        "fDistToRW": 1641.8400878906,
        "vTerminalPos": {
          "x": 147715.125,
          "y": 69.475784301758,
          "z": 38939.109375
        }
      }
    ],
    "position": {
      "x": 148653.765625,
      "y": 69.475784301758,
      "z": 40403.9453125
    },
    "radio_silent": true,
    "runways": [
      {
        "Name": 22,
        "course": 2.3682391643524,
        "length": 2759.2866210938,
        "position": {
          "x": 147687.484375,
          "y": 69.475784301758,
          "z": 39418.7421875
        },
        "width": 60
      }
    ],
    "server_name": "Server Name",
    "unlimited": {
      "aircraft": false,
      "liquids": true,
      "weapon": false
    },
    "warehouse": {
      "aircraft": {
        "A-10C_2": 1,
        "CH-47Fbl1": 1,
        "F-14B": 1,
        "OH58D": 1
      },
      "liquids": {
        "0": 324730.28125,
        "1": 500000,
        "2": 500000,
        "3": 500000
      },
      "weapon": {
        "weapons.bombs.BEER_BOMB": 50,
        "weapons.containers.LANTIRN": 1000,
        "weapons.droptanks.Spitfire_tank_1": 1000,
        "weapons.missiles.AGM_154": 50,
        "weapons.nurs.HYDRA_70_M151_M433": 100
      }
    }
  }
}
```

### `AirbaseSetWarehouseItemResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `item` | `string` | **Yes** | Warehouse item name |
| `server_name` | `string` | **Yes** | Server name |
| `value` | `int` | **Yes** | Quantity value |

#### Example

```json
{
  "item": "weapons.bombs.GBU_38",
  "server_name": "Server Name",
  "value": 50
}
```

### `AirbaseWarehouseResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `warehouse` | `object` | **Yes** | Warehouse data |
| `unlimited` | `object` | **Yes** | Unlimited flags |

#### Example

```json
{
  "unlimited": {
    "aircraft": false,
    "liquids": true,
    "weapon": false
  },
  "warehouse": {
    "aircraft": {
      "A6E": 100,
      "AH-64D_BLK_II": 5,
      "F-16C_50": 1
    },
    "liquids": {
      "0": 500000,
      "1": 500000,
      "2": 500000,
      "3": 500000
    },
    "weapon": {
      "weapons.bombs.GBU_38": 100,
      "weapons.containers.F-15E_AXQ-14_DATALINK": 100,
      "weapons.droptanks.FuelTank_350L": 100,
      "weapons.missiles.AGM_154": 100,
      "weapons.nurs.HYDRA_70_M151_M433": 100
    }
  }
}
```

### `AirbasesResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `airbases` | `list[Airbase]` | **Yes** | Airbases data |

#### Example

```json
{
  "airbases": [
    {
      "alt": 250.00025,
      "coalition": 1,
      "code": "ICAO",
      "dynamic": {
        "allowHotSpawn": false,
        "dynamicSpawnAvailable": true
      },
      "frequencyList": [
        [
          38950000,
          0
        ],
        [
          122200000,
          0
        ],
        [
          250500000,
          0
        ],
        [
          4025000,
          0
        ]
      ],
      "id": "Airbase_Name",
      "lat": 35.732306452624,
      "lng": 37.104127964423,
      "name": "Airbase Name",
      "position": {
        "x": 76048.957031,
        "y": 250.00025,
        "z": 111344.925781
      },
      "runwayList": [
        "09",
        "27"
      ],
      "rwy_heading": 274
    }
  ]
}
```

### `CampaignCredits`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `id` | `int` | **Yes** | Campaign ID |
| `name` | `string` | **Yes** | Campaign name |
| `credits` | `float` | **Yes** | Player's credits in this campaign |
| `rank` | `string \| None` | **Yes** | Player's rank |
| `badge` | `string \| None` | **Yes** | Player's badge |

#### Example

```json
{
  "badge": "https://example.com/rookie_badge.png",
  "credits": 1500.0,
  "id": 1,
  "name": "Summer Campaign 2025",
  "rank": "Rookie"
}
```

### `ConvertCoordinates`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `latlon` | `string` | **Yes** | Latitude and Longitude in decimal degrees |
| `mgrs` | `string` | **Yes** | Cooridnate provided, converted to MGRS |
| `dms` | `string` | **Yes** | Cooridnate provided, converted to Decimal, Minutes, Seconds |
| `ddm` | `string` | **Yes** | Cooridnate provided, converted to Degrees and Decimal Minutes |
| `meters` | `object` | **Yes** | Cooridnate provided, converted to DCS Meters |

#### Example

```json
{
  "ddm": "N35°24.33333 E35°56.93333",
  "dms": "N 35°24'20.00\" E 035°56'56.00\"",
  "latlon": "35.40556, 35.94889",
  "meters": {
    "x": 42430,
    "y": 5719
  },
  "mgrs": "36S YE 67795 22013"
}
```

### `DailyPlayers`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `date` | `datetime` | **Yes** | Date |
| `player_count` | `int` | **Yes** | Player Count |

#### Example

```json
{
  "date": "2025-08-07T12:00:00",
  "player_count": 100
}
```

### `Dynamic`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `dynamicSpawnAvailable` | `bool` | **Yes** | Dynamicspawnavailable |
| `allowHotSpawn` | `bool` | **Yes** | Allowhotspawn |

#### Example

```json
{
  "allowHotSpawn": false,
  "dynamicSpawnAvailable": true
}
```

### `EventEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `mission_id` | `int` | **Yes** | Mission ID |
| `event` | `string` | **Yes** | Event type |
| `init_id` | `string \| None` | No | Initiator UCID |
| `init_side` | `int \| None` | No | Initiator side |
| `init_type` | `string \| None` | No | Initiator type |
| `init_cat` | `string \| None` | No | Initiator category |
| `target_id` | `string \| None` | No | Target UCID |
| `target_side` | `int \| None` | No | Target side |
| `target_type` | `string \| None` | No | Target type |
| `target_cat` | `string \| None` | No | Target category |
| `weapon` | `string \| None` | No | Weapon used in the event |
| `place` | `string \| None` | No | Event location |
| `comment` | `string \| None` | No | Event comment |
| `time` | `datetime` | **Yes** | Event time |

#### Example

```json
{
  "comment": "First kill of the day!",
  "event": "S_EVENT_KILL",
  "init_cat": "Airplanes",
  "init_id": "aabbccddeeffgghhiiffkk1234567890",
  "init_side": 2,
  "init_type": "FA-18C_hornet",
  "mission_id": 1,
  "place": "Over the Caucasus",
  "target_cat": "Airplanes",
  "target_id": "11223344556677889900aabbccddeeff",
  "target_side": 1,
  "target_type": "MiG-29A",
  "time": "2025-08-07T12:00:00",
  "weapon": "AIM-120C"
}
```

### `ExtensionInfo`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Name |
| `version` | `string \| None` | No | Version |
| `value` | `string` | **Yes** | Value |

#### Example

```json
{
  "name": "SRS",
  "value": "127.0.0.1:5002",
  "version": "1.9.0.0"
}
```

### `GreenieboardEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `nick` | `string` | **Yes** | Player name |
| `traps` | `list[TrapEntry]` | **Yes** | List of traps for this player |

#### Example

```json
{
  "nick": "Player1",
  "traps": [
    {
      "comment": "Good pass",
      "grade": "OK",
      "id": 1,
      "night": false,
      "place": "CVN-73",
      "points": 100,
      "time": "2025-08-07T12:00:00",
      "trapcase": 3,
      "unit_type": "F/A-18C",
      "wire": 3
    }
  ]
}
```

### `GreenieboardResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `players` | `list[GreenieboardEntry]` | **Yes** | All players and their traps |

#### Example

```json
{
  "players": [
    {
      "nick": "Player1",
      "traps": [
        {
          "comment": "Good pass",
          "grade": "OK",
          "id": 1,
          "night": false,
          "place": "CVN-73",
          "points": 100,
          "time": "2025-08-07T12:00:00",
          "trapcase": 3,
          "unit_type": "F/A-18C",
          "wire": 3
        }
      ]
    }
  ]
}
```

### `GroupWaypointsResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `group_name` | `string` | **Yes** | Name of the group |
| `group_type` | `string` | **Yes** | Type of the group |
| `waypoints` | `object` | **Yes** | Keyed waypoint dictionary (wp1, wp2, ...) with lat/lon per waypoint |

#### Example

```json
{
  "group_name": "Tanker-1",
  "group_type": "plane",
  "waypoints": {
    "wp1": {
      "lat": 36.00001,
      "lon": 36.00001
    },
    "wp2": {
      "lat": 36.5,
      "lon": 36.5
    }
  }
}
```

### `Highscore`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `playtime` | `list[PlaytimeEntry]` | No | Playtime rankings |
| `Air Targets` | `list[HighscoreEntry]` | No | Air kills rankings |
| `Ships` | `list[HighscoreEntry]` | No | Ship kills rankings |
| `Air Defence` | `list[HighscoreEntry]` | No | SAM kills rankings |
| `Ground Targets` | `list[HighscoreEntry]` | No | Ground kills rankings |
| `KD-Ratio` | `list[HighscoreEntry]` | No | Kill/Death ratio rankings |
| `PvP-KD-Ratio` | `list[HighscoreEntry]` | No | PvP Kill/Death ratio rankings |
| `Most Efficient Killers` | `list[HighscoreEntry]` | No | Kills per hour rankings |
| `Most Wasteful Pilots` | `list[HighscoreEntry]` | No | Crashes per hour rankings |

#### Example

```json
{
  "Air Defence": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 12.0
    }
  ],
  "Air Targets": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 42.0
    }
  ],
  "Ground Targets": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 55.0
    }
  ],
  "KD-Ratio": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 3.5
    }
  ],
  "Most Efficient Killers": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 15.2
    }
  ],
  "Most Wasteful Pilots": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 1.1
    }
  ],
  "PvP-KD-Ratio": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 2.5
    }
  ],
  "Ships": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "value": 3.0
    }
  ],
  "playtime": [
    {
      "date": "2025-08-07T12:00:00",
      "nick": "Player1",
      "playtime": 3600
    }
  ]
}
```

### `HighscoreEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `nick` | `string` | **Yes** | Player nickname |
| `date` | `datetime` | **Yes** | Last seen timestamp |
| `value` | `string` | **Yes** | Score value (varies by category) |

#### Example

```json
{
  "date": "2025-08-07T12:00:00",
  "nick": "Player1",
  "value": 42.0
}
```

### `LeaderBoard`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `items` | `list[TopKill]` | **Yes** | - |
| `total_count` | `int` | **Yes** | Total Count |
| `offset` | `int` | **Yes** | Offset |

#### Example

```json
{
  "items": [
    {
      "credits": 1500,
      "date": "2025-01-01T00:00:00",
      "deaths": 2,
      "deaths_pvp": 0,
      "kdr": 5.0,
      "kdr_pvp": 5.0,
      "kills": 10,
      "kills_pvp": 5,
      "nick": "Special K",
      "playtime": 7200,
      "row_num": 1
    }
  ],
  "offset": 0,
  "total_count": 1
}
```

### `LinkMeResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `token` | `string \| None` | No | 4-digit token for linking DCS and Discord accounts |
| `timestamp` | `string \| None` | No | Expiry timestamp in ISO format |
| `rc` | `int` | **Yes** | Return code bitmask (1=User linked, 2=Link in progress, 4=Force operation) |

#### Example

```json
{
  "rc": 2,
  "timestamp": "2025-08-09T12:00:00+00:00",
  "token": "1234"
}
```

### `MissionBullseye`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `coalition` | `string` | **Yes** | Coalition name ('blue' or 'red') |
| `lat` | `float` | **Yes** | Bullseye latitude in decimal degrees |
| `lng` | `float` | **Yes** | Bullseye longitude in decimal degrees |

#### Example

```json
{
  "coalition": "blue",
  "lat": 36.12345,
  "lng": 36.54321
}
```

### `MissionBullseyesResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `bullseyes` | `list[MissionBullseye]` | **Yes** | List of coalition bullseye coordinates |

#### Example

```json
{
  "bullseyes": [
    {
      "coalition": "blue",
      "lat": 36.12345,
      "lng": 36.54321
    },
    {
      "coalition": "red",
      "lat": 35.98765,
      "lng": 35.45678
    }
  ]
}
```

### `MissionDrawing`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Drawing name |
| `primitiveType` | `string` | **Yes** | Drawing primitive type |
| `text` | `string \| None` | No | Optional drawing text |
| `layerName` | `string \| None` | No | Drawing layer name |
| `visible` | `bool \| None` | No | Whether drawing is visible |
| `mapX` | `float \| None` | No | Drawing origin X in mission meters |
| `mapY` | `float \| None` | No | Drawing origin Y in mission meters |
| `colorString` | `string \| None` | No | Stroke color as ARGB hex string |
| `fillColorString` | `string \| None` | No | Fill color as ARGB hex string |
| `style` | `string \| None` | No | Line or fill style |
| `thickness` | `float \| int \| None` | No | Line thickness |
| `location` | `MissionDrawingPoint \| None` | No | Drawing anchor location |
| `points` | `list[MissionDrawingPoint] \| None` | No | Optional list of drawing points |
| `lineMode` | `string \| None` | No | Line mode (segment, segments, free) |
| `closed` | `bool \| None` | No | Whether line is closed |
| `polygonMode` | `string \| None` | No | Polygon mode (free, circle, oval, rect, arrow) |
| `radius` | `float \| None` | No | Radius for circle/disc polygons |
| `r1` | `float \| None` | No | First oval radius |
| `r2` | `float \| None` | No | Second oval radius |
| `width` | `float \| None` | No | Width for rectangle polygons |
| `height` | `float \| None` | No | Height for rectangle polygons |
| `length` | `float \| None` | No | Length for arrow polygons |
| `angle` | `float \| None` | No | Drawing rotation angle |
| `font` | `string \| None` | No | TextBox font file |
| `fontSize` | `float \| int \| None` | No | TextBox font size |
| `borderThickness` | `float \| int \| None` | No | TextBox border thickness |
| `file` | `string \| None` | No | Icon file name |
| `scale` | `float \| None` | No | Icon scale factor |

#### Example

```json
{
  "colorString": "0xFF0000FF",
  "fillColorString": "0x330000FF",
  "layerName": "Layer 1",
  "location": {
    "lat": 36.12345,
    "lng": 36.54321
  },
  "mapX": 147687.0,
  "mapY": 39418.0,
  "name": "AO Boundary",
  "points": [
    {
      "lat": 36.1,
      "lng": 36.5
    },
    {
      "lat": 36.2,
      "lng": 36.6
    }
  ],
  "primitiveType": "Line",
  "style": "solid",
  "text": "Restricted Area",
  "thickness": 2,
  "visible": true
}
```

### `MissionDrawingPoint`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `lat` | `float` | **Yes** | Latitude in decimal degrees |
| `lng` | `float` | **Yes** | Longitude in decimal degrees |

#### Example

```json
{
  "lat": 36.12345,
  "lng": 36.54321
}
```

### `MissionDrawingsResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `drawings` | `dict[string, list[MissionDrawing]]` | **Yes** | Drawings keyed by layer name; each drawing contains primitive-specific fields |

#### Example

```json
{
  "drawings": {
    "Layer 1": [
      {
        "location": {
          "lat": 36.12345,
          "lng": 36.54321
        },
        "name": "AO Boundary",
        "points": [
          {
            "lat": 36.1,
            "lng": 36.5
          },
          {
            "lat": 36.2,
            "lng": 36.6
          }
        ],
        "primitiveType": "Line",
        "text": null
      }
    ]
  }
}
```

### `MissionEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Mission name without extension |
| `path` | `string` | **Yes** | Relative path to mission file |
| `installed` | `bool` | **Yes** | Whether mission is in the active mission list |

#### Example

```json
{
  "installed": true,
  "name": "Training Mission",
  "path": "Training Mission.miz"
}
```

### `MissionGroupResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Group name |
| `group_id` | `int \| None` | No | DCS group ID |
| `coalition` | `string` | **Yes** | Coalition ('blue', 'red', 'neutral') |
| `group_type` | `string` | **Yes** | Category of the group ('plane', 'helicopter', 'vehicle', 'ship', 'static') |
| `country` | `string \| None` | No | Country name |
| `task` | `string \| None` | No | Main task of the group |
| `hidden` | `bool \| None` | No | Whether the group is hidden on the F10 map/planner |
| `frequency` | `float \| None` | No | Radio frequency in MHz |
| `modulation` | `int \| None` | No | Modulation (0=AM, 1=FM) |
| `start_time` | `float \| None` | No | Group start time in seconds |
| `uncontrolled` | `bool \| None` | No | Whether the group is uncontrolled |
| `unit_count` | `int` | No | Number of units in the group |
| `units` | `list[MissionGroupUnit]` | No | Units in the group |
| `waypoints` | `list[MissionGroupWaypoint]` | No | Waypoints for the group |
| `raw` | `object \| None` | No | Raw group mission definition table if available |

#### Example

```json
{
  "coalition": "blue",
  "country": "USA",
  "frequency": 251.0,
  "group_id": 1,
  "group_type": "plane",
  "hidden": false,
  "modulation": 0,
  "name": "Enfield 1",
  "start_time": 0.0,
  "task": "CAP",
  "uncontrolled": false,
  "unit_count": 1,
  "units": [
    {
      "alt": 5000.0,
      "callsign": "Enfield 1-1",
      "heading": 1.57,
      "lat": 35.12345,
      "livery_id": "16th FS",
      "lon": 36.54321,
      "name": "Enfield 1-1",
      "onboard_num": "010",
      "skill": "High",
      "speed": 220.0,
      "type": "F-16C_50",
      "unit_id": 1,
      "x": 42430.0,
      "y": 5719.0
    }
  ],
  "waypoints": [
    {
      "action": "Turning Point",
      "alt": 5000.0,
      "eta": 0.0,
      "lat": 35.12345,
      "lon": 36.54321,
      "name": "WP 1",
      "speed": 220.0,
      "type": "Turning Point",
      "x": 42430.0,
      "y": 5719.0
    }
  ]
}
```

### `MissionGroupSummary`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `group_type` | `string` | **Yes** | Category of the group ('plane', 'helicopter', 'vehicle', 'ship', 'static') |
| `name` | `string` | **Yes** | Group name |
| `task` | `string \| None` | No | Main task of the group |
| `unit_count` | `int` | No | Number of units in the group |

#### Example

```json
{
  "group_type": "plane",
  "name": "Enfield 1",
  "task": "CAP",
  "unit_count": 1
}
```

### `MissionGroupUnit`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Unit name |
| `unit_id` | `int \| None` | No | DCS unit ID |
| `type` | `string` | **Yes** | Unit type name |
| `skill` | `string \| None` | No | Unit skill level (e.g. 'Player', 'Client', 'High') |
| `lat` | `float \| None` | No | Unit latitude in decimal degrees |
| `lon` | `float \| None` | No | Unit longitude in decimal degrees |
| `alt` | `float \| None` | No | Unit altitude in meters |
| `heading` | `float \| None` | No | Unit heading in radians |
| `speed` | `float \| None` | No | Unit speed in m/s |
| `callsign` | `string \| int \| object \| None` | No | Unit callsign |
| `onboard_num` | `string \| None` | No | Unit onboard/tail number |
| `livery_id` | `string \| None` | No | Unit livery ID |
| `x` | `float \| None` | No | DCS X coordinate in meters |
| `y` | `float \| None` | No | DCS Y coordinate in meters |

#### Example

```json
{
  "alt": 5000.0,
  "callsign": "Enfield 1-1",
  "heading": 1.57,
  "lat": 35.12345,
  "livery_id": "16th FS",
  "lon": 36.54321,
  "name": "Enfield 1-1",
  "onboard_num": "010",
  "skill": "High",
  "speed": 220.0,
  "type": "F-16C_50",
  "unit_id": 1,
  "x": 42430.0,
  "y": 5719.0
}
```

### `MissionGroupWaypoint`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string \| None` | No | Waypoint name |
| `lat` | `float \| None` | No | Waypoint latitude in decimal degrees |
| `lon` | `float \| None` | No | Waypoint longitude in decimal degrees |
| `alt` | `float \| None` | No | Waypoint altitude in meters |
| `speed` | `float \| None` | No | Waypoint speed in m/s |
| `action` | `string \| None` | No | Waypoint action |
| `type` | `string \| None` | No | Waypoint type |
| `eta` | `float \| None` | No | Estimated time of arrival in seconds from mission start |
| `x` | `float \| None` | No | DCS X coordinate in meters |
| `y` | `float \| None` | No | DCS Y coordinate in meters |

#### Example

```json
{
  "action": "Turning Point",
  "alt": 5000.0,
  "eta": 0.0,
  "lat": 35.12345,
  "lon": 36.54321,
  "name": "WP 1",
  "speed": 220.0,
  "type": "Turning Point",
  "x": 42430.0,
  "y": 5719.0
}
```

### `MissionGroupsResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `groups` | `list[MissionGroupSummary]` | No | List of groups in the mission |

#### Example

```json
{
  "groups": [
    {
      "group_type": "plane",
      "name": "Enfield 1",
      "task": "CAP",
      "unit_count": 1
    }
  ]
}
```

### `MissionInfo`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Name |
| `uptime` | `int` | **Yes** | Uptime |
| `date_time` | `string` | **Yes** | Date Time |
| `theatre` | `string` | **Yes** | Theatre |
| `blue_slots` | `int \| None` | No | Blue Slots |
| `blue_slots_used` | `int \| None` | No | Blue Slots Used |
| `red_slots` | `int \| None` | No | Red Slots |
| `red_slots_used` | `int \| None` | No | Red Slots Used |
| `restart_time` | `int \| None` | No | Restart Time |

#### Example

```json
{
  "blue_slots": 20,
  "blue_slots_used": 5,
  "date_time": "2025-08-07 12:00:00",
  "name": "Training Mission",
  "red_slots": 20,
  "red_slots_used": 3,
  "restart_time": 1691424000,
  "theatre": "Caucasus",
  "uptime": 3600
}
```

### `MissionLoadResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Mission 'Training Mission.miz' loaded on server 'DCS Server'.",
  "status": "success"
}
```

### `MissionPauseResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Mission on server 'DCS Server' paused.",
  "status": "success"
}
```

### `MissionRestartResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Mission on server 'DCS Server' restarted.",
  "status": "success"
}
```

### `MissionUnitLoadoutItem`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `displayName` | `string` | **Yes** | Display name of the weapon or store |
| `count` | `int` | **Yes** | Remaining count |

#### Example

```json
{
  "count": 2,
  "displayName": "AIM-120C AMRAAM"
}
```

### `MissionUnitLocation`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `lat` | `float` | **Yes** | Current latitude in decimal degrees |
| `lon` | `float` | **Yes** | Current longitude in decimal degrees |
| `alt` | `float` | **Yes** | Current altitude in meters |

#### Example

```json
{
  "alt": 58.6,
  "lat": 13.58402,
  "lon": 144.93082
}
```

### `MissionUnitNavAid`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `active` | `bool` | **Yes** | Whether this navaid is active |
| `channel` | `int \| None` | No | Configured channel if available |
| `modeChannel` | `string \| int \| None` | No | TACAN mode channel, if available |

#### Example

```json
{
  "active": true,
  "channel": 67,
  "modeChannel": "X"
}
```

### `MissionUnitResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `type` | `string` | **Yes** | DCS unit type name |
| `group_name` | `string` | **Yes** | DCS group name |
| `unit_name` | `string` | **Yes** | DCS unit name |
| `current_location` | `MissionUnitLocation` | **Yes** | Current unit location |
| `speed` | `float` | **Yes** | Current unit speed in m/s |
| `fuel_percentage` | `float \| None` | No | Current fuel fraction, where 1.0 is 100% |
| `life` | `float \| int \| None` | No | Current unit life value |
| `in_air` | `bool \| None` | No | Whether the unit is currently in the air |
| `player_name` | `string \| None` | No | Player name occupying this unit, if any |
| `loadout` | `dict[string, MissionUnitLoadoutItem]` | **Yes** | Loadout keyed by weapon type name |
| `tacan` | `MissionUnitNavAid` | **Yes** | TACAN status and channel data |
| `icls` | `MissionUnitNavAid` | **Yes** | ICLS status and channel data |
| `waypoints` | `list[MissionUnitWaypoint] \| None` | No | Mission waypoints, if available |

#### Example

```json
{
  "current_location": {
    "alt": 58.6,
    "lat": 13.58402,
    "lon": 144.93082
  },
  "fuel_percentage": 0.85,
  "group_name": "Andersen AFB Group",
  "icls": {
    "active": false,
    "channel": null,
    "modeChannel": null
  },
  "in_air": false,
  "life": 100.0,
  "loadout": {
    "AIM-120C": {
      "count": 2,
      "displayName": "AIM-120C AMRAAM"
    }
  },
  "player_name": "PilotNick",
  "speed": 0.0,
  "tacan": {
    "active": true,
    "channel": 67,
    "modeChannel": "X"
  },
  "type": "FA-18C_hornet",
  "unit_name": "Andersen AFB_F/A-18C Lot 20_0-1",
  "waypoints": [
    {
      "alt": 3000.0,
      "lat": 13.6,
      "lng": 145.0,
      "speed": 180.0
    }
  ]
}
```

### `MissionUnitWaypoint`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `lat` | `float` | **Yes** | Waypoint latitude in decimal degrees |
| `lng` | `float` | **Yes** | Waypoint longitude in decimal degrees |
| `alt` | `float \| None` | No | Waypoint altitude in meters |
| `speed` | `float \| None` | No | Waypoint speed in m/s |

#### Example

```json
{
  "alt": 3000.0,
  "lat": 13.6,
  "lng": 145.0,
  "speed": 180.0
}
```

### `MissionUnpauseResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Mission on server 'DCS Server' resumed.",
  "status": "success"
}
```

### `MissionUploadResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Mission 'Training Mission.miz' uploaded to server 'DCS Server'.",
  "status": "success"
}
```

### `MissionsResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `missions` | `list[MissionEntry]` | **Yes** | List of available missions |
| `count` | `int` | **Yes** | Total count of missions |

#### Example

```json
{
  "count": 2,
  "missions": [
    {
      "installed": true,
      "name": "Training Mission",
      "path": "Training Mission.miz"
    },
    {
      "installed": false,
      "name": "Combat Scenario",
      "path": "scenarios/Combat Scenario.miz"
    }
  ]
}
```

### `ModuleStats`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `module` | `string` | **Yes** | Aircraft/module name |
| `kills` | `int \| None` | No | Number of kills with this module |
| `deaths` | `int \| None` | No | Number of deaths with this module |
| `kdr` | `string \| None` | No | Kill/Death ratio with this module |
| `playtime` | `int \| None` | No | Total playtime with this module in seconds |

#### Example

```json
{
  "deaths": 10,
  "kdr": 3.0,
  "kills": 30,
  "module": "F/A-18C",
  "playtime": 3600
}
```

### `NodeRestartResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |
| `nodes` | `list[string]` | **Yes** | Nodes that are restarting |

#### Example

```json
{
  "message": "Node(s) node1 restarting.",
  "nodes": [
    "node1"
  ],
  "status": "success"
}
```

### `PlayerEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `nick` | `string` | **Yes** | Player name |
| `side` | `string` | **Yes** | Player side |
| `unit_type` | `string` | **Yes** | Type of aircraft |
| `callsign` | `string` | **Yes** | Callsign of the aircraft |
| `radios` | `list[int]` | **Yes** | List of radios |

#### Example

```json
{
  "callsign": "Chevy 1-1",
  "nick": "Pilot1",
  "radios": [
    127500000,
    251000000
  ],
  "side": "blue",
  "unit_type": "FA-18C_hornet"
}
```

### `PlayerInfo`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `current_server` | `string \| None` | No | Current server |
| `overall` | `PlayerStats` | **Yes** | Overall statistics |
| `last_session` | `PlayerStats` | **Yes** | Statistics of the last session |
| `module_stats` | `list[ModuleStats]` | No | Statistics by module |
| `credits` | `CampaignCredits \| None` | No | Campaign credits of this player |
| `squadrons` | `list[PlayerSquadron]` | No | Squadrons the player is a member of |

#### Example

```json
{
  "credits": {
    "badge": "https://example.com/rookie_badge.png",
    "credits": 1500.0,
    "id": 1,
    "name": "Summer Campaign 2025",
    "rank": "Rookie"
  },
  "current_server": "DCS Server",
  "last_session": {
    "crashes": 0,
    "deaths": 2,
    "deaths_ground": 0,
    "deaths_helicopters": 0,
    "deaths_planes": 1,
    "deaths_pvp": 1,
    "deaths_sams": 1,
    "deaths_ships": 0,
    "ejections": 0,
    "kdr": 5.0,
    "kdrByModule": [
      {
        "kdr": 5.0,
        "module": "F/A-18C"
      }
    ],
    "kdr_pvp": 5.0,
    "kills": 10,
    "killsByModule": [
      {
        "kills": 10,
        "module": "F/A-18C"
      }
    ],
    "kills_ground": 3,
    "kills_helicopters": 1,
    "kills_planes": 4,
    "kills_pvp": 5,
    "kills_sams": 2,
    "kills_ships": 0,
    "landings": 3,
    "playtime": 3600,
    "takeoffs": 3,
    "teamkills": 0
  },
  "module_stats": [
    {
      "deaths": 10,
      "kdr": 3.0,
      "kills": 30,
      "module": "F/A-18C",
      "playtime": 3600
    }
  ],
  "overall": {
    "crashes": 22,
    "deaths": 30,
    "deaths_ground": 3,
    "deaths_helicopters": 3,
    "deaths_planes": 15,
    "deaths_pvp": 25,
    "deaths_sams": 8,
    "deaths_ships": 1,
    "ejections": 8,
    "kdr": 5.0,
    "kdrByModule": [
      {
        "kdr": 3.5,
        "module": "F/A-18C"
      }
    ],
    "kdr_pvp": 3.2,
    "kills": 150,
    "killsByModule": [
      {
        "kills": 50,
        "module": "F/A-18C"
      }
    ],
    "kills_ground": 50,
    "kills_helicopters": 15,
    "kills_planes": 60,
    "kills_pvp": 80,
    "kills_sams": 20,
    "kills_ships": 5,
    "landings": 270,
    "playtime": 7200,
    "takeoffs": 300,
    "teamkills": 1
  },
  "squadrons": [
    {
      "image_url": "https://example.com/squadron-logo.png",
      "name": "Red Devils"
    }
  ]
}
```

### `PlayerSquadron`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Squadron name |
| `image_url` | `string` | **Yes** | URL of the squadron's image |

#### Example

```json
{
  "image_url": "https://example.com/squadron-logo.png",
  "name": "Red Devils"
}
```

### `PlayerStats`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `playtime` | `int` | **Yes** | Total playtime in seconds |
| `kills` | `int` | **Yes** | Total kills |
| `deaths` | `int` | **Yes** | Total deaths |
| `kills_pvp` | `int` | **Yes** | Total PvP kills |
| `deaths_pvp` | `int` | **Yes** | Total PvP deaths |
| `kills_planes` | `int` | **Yes** | Total plane kills |
| `kills_helicopters` | `int` | **Yes** | Total helicopter kills |
| `kills_ships` | `int` | **Yes** | Total ship kills |
| `kills_sams` | `int` | **Yes** | Total SAM kills |
| `kills_ground` | `int` | **Yes** | Total ground kills |
| `deaths_planes` | `int` | **Yes** | Total plane deaths |
| `deaths_helicopters` | `int` | **Yes** | Total helicopter deaths |
| `deaths_ships` | `int` | **Yes** | Total ship deaths |
| `deaths_sams` | `int` | **Yes** | Total SAM deaths |
| `deaths_ground` | `int` | **Yes** | Total ground deaths |
| `takeoffs` | `int` | **Yes** | Number of takeoffs |
| `landings` | `int` | **Yes** | Number of landings |
| `ejections` | `int` | **Yes** | Number of ejections |
| `crashes` | `int` | **Yes** | Number of crashes |
| `teamkills` | `int` | **Yes** | Number of team kills |
| `kdr` | `string` | **Yes** | Kill/death ratio |
| `kdr_pvp` | `string` | **Yes** | PvP Kill/death ratio |
| `killsByModule` | `list[ModuleStats]` | No | PvP-Kills breakdown by module |
| `kdrByModule` | `list[ModuleStats]` | No | PvP-KDR breakdown by module |

#### Example

```json
{
  "crashes": 15,
  "deaths": 20,
  "deaths_ground": 2,
  "deaths_helicopters": 2,
  "deaths_planes": 10,
  "deaths_pvp": 20,
  "deaths_sams": 5,
  "deaths_ships": 1,
  "ejections": 5,
  "kdr": 2.5,
  "kdrByModule": [
    {
      "kdr": 2.5,
      "module": "F/A-18C"
    }
  ],
  "kdr_pvp": 2.5,
  "kills": 100,
  "killsByModule": [
    {
      "kills": 30,
      "module": "F/A-18C"
    }
  ],
  "kills_ground": 30,
  "kills_helicopters": 10,
  "kills_planes": 40,
  "kills_pvp": 50,
  "kills_sams": 15,
  "kills_ships": 5,
  "landings": 180,
  "playtime": 3600,
  "takeoffs": 200,
  "teamkills": 2
}
```

### `PlaytimeEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `nick` | `string` | **Yes** | Player nickname |
| `date` | `datetime` | **Yes** | Last seen timestamp |
| `playtime` | `int` | **Yes** | Total playtime in seconds |

#### Example

```json
{
  "date": "2025-08-07T12:00:00",
  "nick": "Player1",
  "playtime": 3600
}
```

### `Position`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `y` | `float` | **Yes** | Y |
| `x` | `float` | **Yes** | X |
| `z` | `float` | **Yes** | Z |

#### Example

```json
{
  "x": 76048.95,
  "y": 250.0,
  "z": 111344.92
}
```

### `PressureInfo`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `pressureHPA` | `float` | **Yes** | Pressure in hPa |
| `pressureMM` | `float` | **Yes** | Pressure in mmHg |
| `pressureIN` | `float` | **Yes** | Pressure in inHg |

#### Example

```json
{
  "pressureHPA": 1013.25,
  "pressureIN": 29.92,
  "pressureMM": 760.0
}
```

### `RefuelingEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `module` | `string` | **Yes** | Aircraft |
| `tanker` | `string` | **Yes** | Tanker used |
| `refuelings` | `int` | **Yes** | # of refuelings |
| `fuel_taken` | `int` | **Yes** | Fuel taken in lbs |
| `avg_fuel` | `float` | **Yes** | Avg fuel taken per refueling |
| `avg_time` | `float` | **Yes** | Avg time to refuel |
| `completed_transfers` | `int` | **Yes** | Number of transfer complete |

#### Example

```json
{
  "avg_fuel": 1700.0,
  "avg_time": 30.5,
  "completed_transfers": 4,
  "fuel_taken": 8500,
  "module": "F-16C_50",
  "refuelings": 5,
  "tanker": "KC-135"
}
```

### `ServerAttendanceStats`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `current_players` | `int` | **Yes** | Current number of active players |
| `unique_players_24h` | `int` | **Yes** | Unique players in last 24 hours |
| `total_playtime_hours_24h` | `float` | **Yes** | Total playtime hours in last 24 hours |
| `discord_members_24h` | `int` | **Yes** | Discord members who played in last 24 hours |
| `unique_players_7d` | `int` | **Yes** | Unique players in last 7 days |
| `total_playtime_hours_7d` | `float` | **Yes** | Total playtime hours in last 7 days |
| `discord_members_7d` | `int` | **Yes** | Discord members who played in last 7 days |
| `unique_players_30d` | `int` | **Yes** | Unique players in last 30 days |
| `total_playtime_hours_30d` | `float` | **Yes** | Total playtime hours in last 30 days |
| `discord_members_30d` | `int` | **Yes** | Discord members who played in last 30 days |
| `daily_trend` | `list[object]` | No | Daily unique player counts for trend analysis |
| `top_theatres` | `list[TopTheatre]` | No | Top theatres by playtime |
| `top_missions` | `list[TopMission]` | No | Top missions by playtime |
| `top_modules` | `list[TopModule]` | No | Top modules by playtime and usage |
| `total_sorties` | `int \| None` | No | Total sorties, as this field has always been called: a SESSION count (one per seat taken), not a flight count. Read `total_sessions`; this name stays for API compatibility |
| `total_sessions` | `int \| None` | No | Total sessions: one per seat taken. The same count `total_sorties` carries |
| `total_kills` | `int \| None` | No | Total kills |
| `total_deaths` | `int \| None` | No | Total deaths |
| `total_pvp_kills` | `int \| None` | No | Total PvP kills |
| `total_pvp_deaths` | `int \| None` | No | Total PvP deaths |

#### Example

```json
{
  "current_players": 8,
  "daily_trend": [
    {
      "date": "2025-12-24",
      "unique_players": 15
    },
    {
      "date": "2025-12-25",
      "unique_players": 18
    }
  ],
  "discord_members_24h": 12,
  "discord_members_30d": 65,
  "discord_members_7d": 28,
  "top_missions": [
    {
      "mission_name": "Training Map",
      "playtime_hours": 1200
    },
    {
      "mission_name": "Combat Mission",
      "playtime_hours": 800
    }
  ],
  "top_modules": [
    {
      "module": "F/A-18C",
      "playtime_hours": 800,
      "total_uses": 127,
      "unique_players": 45
    }
  ],
  "top_theatres": [
    {
      "playtime_hours": 2500,
      "theatre": "Caucasus"
    },
    {
      "playtime_hours": 347,
      "theatre": "Syria"
    }
  ],
  "total_deaths": 567,
  "total_kills": 892,
  "total_playtime_hours_24h": 45.5,
  "total_playtime_hours_30d": 720.8,
  "total_playtime_hours_7d": 180.2,
  "total_pvp_deaths": 189,
  "total_pvp_kills": 234,
  "total_sessions": 1245,
  "total_sorties": 1245,
  "unique_players_24h": 15,
  "unique_players_30d": 85,
  "unique_players_7d": 35
}
```

### `ServerInfo`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Name of the server |
| `description` | `string` | **Yes** | Description of the server |
| `status` | `string` | **Yes** | Server status |
| `address` | `string` | **Yes** | IP address and port |
| `password` | `string` | **Yes** | Server password |
| `restart_time` | `datetime \| None` | No | Restart time |
| `max_players` | `int \| None` | No | Maximum number of players |
| `require_pure_clients` | `bool` | **Yes** | Whether to require pure clients |
| `require_pure_models` | `bool` | **Yes** | Whether to require pure models |
| `require_pure_scripts` | `bool` | **Yes** | Whether to require pure scripts |
| `require_pure_textures` | `bool` | **Yes** | Whether to require pure textures |
| `mission` | `MissionInfo \| None` | No | Mission info |
| `extensions` | `list[ExtensionInfo]` | No | - |
| `players` | `list[PlayerEntry]` | No | - |
| `weather` | `WeatherInfo \| None` | No | Current weather information |

#### Example

```json
{
  "address": "127.0.0.1:10308",
  "description": "Public Dedicated Server",
  "extensions": [
    {
      "name": "SRS",
      "value": "127.0.0.1:5002",
      "version": "1.9.0.0"
    }
  ],
  "max_players": 32,
  "mission": {
    "blue_slots": 20,
    "blue_slots_used": 5,
    "date_time": "2025-08-07 12:00:00",
    "name": "Training Mission",
    "red_slots": 20,
    "red_slots_used": 3,
    "restart_time": 1691424000,
    "theatre": "Caucasus",
    "uptime": 3600
  },
  "name": "DCS Server",
  "password": "secret",
  "players": [
    {
      "callsign": "Chevy 1-1",
      "nick": "Pilot1",
      "radios": [
        127500000,
        251000000
      ],
      "side": "blue",
      "unit_type": "FA-18C_hornet"
    }
  ],
  "require_pure_clients": true,
  "require_pure_models": true,
  "require_pure_scripts": true,
  "require_pure_textures": true,
  "restart_time": "2025-08-07T12:00:00",
  "status": "running",
  "weather": {
    "clouds_base": 8000,
    "clouds_density": 4,
    "clouds_thickness": 1000,
    "dust_enabled": false,
    "fog_enabled": false,
    "precipitation": 0,
    "pressure": 760.0,
    "temperature": 15.5,
    "visibility": 9999,
    "wind_direction": 270,
    "wind_speed": 5.2
  }
}
```

### `ServerRestartResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Server 'DCS Server' restarted.",
  "status": "success"
}
```

### `ServerShutdownResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation (success, or pending with when_empty) |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Server 'DCS Server' shut down.",
  "status": "success"
}
```

### `ServerStartResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Server 'DCS Server' started.",
  "status": "success"
}
```

### `ServerStats`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `totalPlayers` | `int` | **Yes** | Totalplayers |
| `avgPlaytime` | `int` | **Yes** | Avgplaytime |
| `totalPlaytime` | `int` | **Yes** | Totalplaytime |
| `activePlayers` | `int` | **Yes** | Activeplayers |
| `totalSorties` | `int` | **Yes** | Totalsorties |
| `totalSessions` | `int` | **Yes** | Totalsessions |
| `totalKills` | `int` | **Yes** | Totalkills |
| `totalDeaths` | `int` | **Yes** | Totaldeaths |
| `totalPvPKills` | `int` | **Yes** | Totalpvpkills |
| `totalPvPDeaths` | `int` | **Yes** | Totalpvpdeaths |
| `daily_players` | `list[DailyPlayers]` | **Yes** | - |

#### Example

```json
{
  "activePlayers": 50,
  "avgPlaytime": 120,
  "daily_players": [
    {
      "date": "2025-08-07T12:00:00",
      "player_count": 100
    }
  ],
  "totalDeaths": 50,
  "totalKills": 100,
  "totalPlayers": 100,
  "totalPlaytime": 3600,
  "totalPvPDeaths": 20,
  "totalPvPKills": 30,
  "totalSessions": 100,
  "totalSorties": 100
}
```

### `ServerStopResponse`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `status` | `string` | **Yes** | Status of the operation |
| `message` | `string` | **Yes** | Status message |

#### Example

```json
{
  "message": "Server 'DCS Server' stopped.",
  "status": "success"
}
```

### `SquadronCampaignCredit`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `campaign` | `string \| None` | No | Campaign name |
| `credits` | `float \| None` | No | Squadron's credits in the campaign |

#### Example

```json
{
  "campaign": "Summer Campaign 2025",
  "credits": 1500.0
}
```

### `SquadronInfo`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `name` | `string` | **Yes** | Name of the squadron |
| `description` | `string \| None` | No | Description of the squadron |
| `image_url` | `string` | **Yes** | URL to the squadron's image |
| `locked` | `bool` | **Yes** | Whether the squadron is locked |
| `role` | `string \| None` | No | Discord role name associated with the squadron |
| `members` | `list[UserEntry]` | No | - |

#### Example

```json
{
  "description": "Elite Fighter Squadron",
  "image_url": "https://example.com/squadron-logo.png",
  "locked": true,
  "members": [
    {
      "current_server": "My Fancy Server",
      "date": "2025-08-07T12:00:00",
      "discord_id": 123456789012345678,
      "nick": "Player1",
      "ucid": "aabbccddeeffgghhiiffkk1234567890"
    }
  ],
  "name": "Red Devils",
  "role": "Squadron Leader"
}
```

### `TopKill`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `row_num` | `int` | **Yes** | Row number |
| `nick` | `string` | **Yes** | Player's nickname |
| `date` | `datetime` | **Yes** | Last seen date of that player in ISO-format |
| `kills` | `int` | **Yes** | Number of kills |
| `deaths` | `int` | **Yes** | Number of deaths |
| `kdr` | `float` | **Yes** | Kill/Death ratio |
| `kills_pvp` | `int` | **Yes** | Number of kills in PvP |
| `deaths_pvp` | `int` | **Yes** | Number of deaths in PvP |
| `kdr_pvp` | `float` | **Yes** | Kill/Death ratio in PvP |
| `playtime` | `int` | **Yes** | Total playtime in seconds |
| `credits` | `int` | **Yes** | Total credits earned |

#### Example

```json
{
  "credits": 1500,
  "date": "2025-01-01T00:00:00",
  "deaths": 2,
  "deaths_pvp": 0,
  "kdr": 5.0,
  "kdr_pvp": 5.0,
  "kills": 10,
  "kills_pvp": 5,
  "nick": "Special K",
  "playtime": 7200,
  "row_num": 1
}
```

### `TopMission`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `mission_name` | `string` | **Yes** | Mission Name |
| `playtime_hours` | `int` | **Yes** | Playtime Hours |

#### Example

```json
{
  "mission_name": "Training Map",
  "playtime_hours": 1200
}
```

### `TopModule`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `module` | `string` | **Yes** | Module |
| `playtime_hours` | `int` | **Yes** | Playtime Hours |
| `unique_players` | `int` | **Yes** | Unique Players |
| `total_uses` | `int` | **Yes** | Total Uses |

#### Example

```json
{
  "module": "F/A-18C",
  "playtime_hours": 800,
  "total_uses": 127,
  "unique_players": 45
}
```

### `TopTheatre`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `theatre` | `string` | **Yes** | Theatre |
| `playtime_hours` | `int` | **Yes** | Playtime Hours |

#### Example

```json
{
  "playtime_hours": 2500,
  "theatre": "Caucasus"
}
```

### `TrapEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `id` | `int` | **Yes** | Trap ID |
| `unit_type` | `string` | **Yes** | Type of aircraft |
| `grade` | `string` | **Yes** | Landing grade |
| `comment` | `string` | **Yes** | Landing comment |
| `place` | `string` | **Yes** | Landing location |
| `trapcase` | `int` | **Yes** | Trap case number |
| `wire` | `int \| None` | No | Arresting wire number |
| `night` | `bool` | **Yes** | Whether landing was at night |
| `points` | `int` | **Yes** | Points awarded for the trap |
| `time` | `datetime` | **Yes** | Time of the trap |
| `trapdata` | `object \| None` | No | Detailled trap data |
| `tgroove` | `float \| None` | No | Time in the Goove |
| `landingdist` | `int \| None` | No | Landing distance |
| `wind` | `int \| None` | No | Wind |

#### Example

```json
{
  "comment": "Good pass",
  "grade": "OK",
  "id": 1,
  "landingdist": -86,
  "night": false,
  "place": "CVN-73",
  "points": 100,
  "tgroove": 15.7,
  "time": "2025-08-07T12:00:00",
  "trapcase": 3,
  "trapdata": {
    "Alt": [
      185.0,
      165.0,
      145.0,
      125.0,
      105.0
    ],
    "AoA": [
      8.1,
      8.0,
      8.2,
      8.3,
      8.1
    ],
    "X": [
      1200.0,
      1100.0,
      1000.0,
      900.0,
      800.0
    ],
    "Z": [
      -12.5,
      -10.8,
      -8.3,
      -5.2,
      -2.1
    ]
  },
  "unit_type": "F/A-18C",
  "wind": 25,
  "wire": 3
}
```

### `Trueskill`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `nick` | `string` | **Yes** | Player's nickname |
| `date` | `datetime` | **Yes** | Last seen date of that player in ISO-format |
| `kills_pvp` | `int` | **Yes** | Number of PvP kills |
| `deaths_pvp` | `int` | **Yes** | Number of deaths by other players |
| `TrueSkill` | `float` | **Yes** | TrueSkill:tm: Rating of that player |

#### Example

```json
{
  "TrueSkill": 18.6,
  "date": "2025-01-01T00:00:00",
  "deaths_pvp": 2,
  "kills_pvp": 10,
  "nick": "Special K"
}
```

### `UserEntry`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `ucid` | `string` | **Yes** | DCS account ID |
| `discord_id` | `int` | **Yes** | Discord user ID |
| `nick` | `string` | **Yes** | Player nickname |
| `date` | `datetime \| None` | No | Last seen timestamp, null if the player never connected |
| `current_server` | `string \| None` | No | Current server |

#### Example

```json
{
  "current_server": "My Fancy Server",
  "date": "2025-08-07T12:00:00",
  "discord_id": 123456789012345678,
  "nick": "Player1",
  "ucid": "aabbccddeeffgghhiiffkk1234567890"
}
```

### `WeaponPK`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `weapon` | `string` | **Yes** | Weapon type |
| `shots` | `int` | **Yes** | Number of shots fired |
| `hits` | `int` | **Yes** | Number of hits |
| `pk` | `string` | **Yes** | Probability of killing |

#### Example

```json
{
  "hits": 10,
  "pk": 0.5,
  "shots": 20,
  "weapon": "AIM-120C"
}
```

### `WeatherInfo`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `temperature` | `float \| None` | No | Temperature in Celsius |
| `wind_speed` | `float \| None` | No | Wind speed in kts |
| `wind_direction` | `int \| None` | No | Wind direction in degrees |
| `turbulence` | `float \| None` | No | Turbulence at ground in kts |
| `pressure` | `float \| None` | No | Atmospheric pressure in mmHg |
| `clouds_base` | `int \| None` | No | Cloud base altitude in feet |
| `clouds_density` | `int \| None` | No | Cloud density (0-10) |
| `clouds_thickness` | `int \| None` | No | Cloud thickness in feet |
| `precipitation` | `int \| None` | No | Precipitation type (0=none, 1=rain, 2=thunderstorm, 3=snow) |
| `fog_enabled` | `bool \| None` | No | Fog enabled |
| `dust_enabled` | `bool \| None` | No | Dust storm enabled |
| `visibility` | `int \| None` | No | Visibility in meters |

#### Example

```json
{
  "clouds_base": 8000,
  "clouds_density": 4,
  "clouds_thickness": 1000,
  "dust_enabled": false,
  "fog_enabled": false,
  "precipitation": 0,
  "pressure": 760.0,
  "temperature": 15.5,
  "visibility": 9999,
  "wind_direction": 270,
  "wind_speed": 5.2
}
```

### `WindInfo`

| Property | Type | Required | Description |
|----------|------|----------|-------------|
| `speed` | `float` | **Yes** | Wind speed in m/s |
| `dir` | `float` | **Yes** | Wind direction in degrees |

#### Example

```json
{
  "dir": 270.0,
  "speed": 5.2
}
```
