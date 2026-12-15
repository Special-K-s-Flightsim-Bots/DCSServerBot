# Plugin RestAPI
This API provides a very simple RestAPI that you can use together with the [WebService](../../services/webservice/README.md).
You can use it to power the [DCS Statistics Dasboard](https://github.com/Penfold-88/DCS-Statistics-Dashboard).

## Configuration
As RestAPI is an optional plugin, you need to activate it in main.yaml first like so:
```yaml
# config/main.yaml
opt_plugins:
  - restapi
```

You can configure the RestAPI endpoints in your config\plugins\restapi.yaml like so:
```yaml
# config/plugins/restapi.yaml
DEFAULT:
  prefix: /stats            # Optional: use this prefix (you can omit the leading / if you like)
  auth:
    api_key: "CHANGE_ME"
    jwt:
      key: "some-shared-token-key"
      jwks_url: https://digitalkneeboardsimulator.com/api/pubkey  # the URL of your JWKS

  security:
    # Defines which source networks are treated as "trusted".
    # Trusted requests can use separate endpoint auth rules from remote requests.
    # Loopback is always "local" and does not need to be listed here.
    trusted:
      - 10.0.0.0/8
      - 172.16.0.0/12
      - 192.168.0.0/16
      - fc00::/7
    
    # optional fallback if an endpoint has no explicit rule
    default:
      local: none           # We do not need any auth when we connect through the loopback interface
      trusted: api_key      # We need an API key if we connect through trusted networks
      remote: jwt           # We need a JWT if we connect through the internet
      # remote: disabled    # You can also disable connections from specific networks at all like so.

  endpoints:                # endpoint configuration
    servers:                # /servers
      security:
        local: none
        trusted: none
        remote: api_key

      filter:               # config parameter (in this case, the server filter list)
        - 'MyPrivateServer' # Do not show a server named "MyPrivateServer"
        - '(.*)Private(.*)' # Do not show any server that has "Private" in its name 
      include_weather: true # Include weather information in /servers endpoint (default: true)
    
    server_attendance:      # /server_attendance 
      enabled: true         # Enable the server attendance statistics endpoint (default: true)
      security:
        local: none
        trusted: api_key
        remote: jwt
```

### Keys for one DCS Admin's servers
`/dks register` writes `auth.jwt.key` when an Admin runs it. When a DCS Admin runs it, it adds an entry to
`auth.jwt.links` instead:
```yaml
    jwt:
      links:
        - key: "another-token-key"
          owner: 123456789012345678     # Discord user id of the DCS Admin
```
A JWT with such a key reaches only the servers its owner manages as a DCS Admin (`managed_by`, see the
[DKS plugin](../dks/README.md#admin-and-dcs-admin)). It can call only these GET endpoints, with one
`server_name` it reaches: `servers` (lists only those servers), `airbases`, `airbase`, `airbase/atis`,
`airbase/warehouse`, `mission/group/waypoints`, `mission/group`, `mission/groups`, `mission/bullseyes`,
`mission/drawings`, `mission/unit`. Other endpoints answer 403, other servers 404. Changes to `auth.jwt` that
you make by hand take effect when the RestAPI plugin reloads.

### The two surfaces, and their switches

The plugin serves two surfaces from the same `DEFAULT` block and the same auth rules:

- the **legacy surface** — the paths in the table below (`/servers`, `/airbase`, ...), mounted on the
  optional `prefix`;
- the **machine API v1** — a fixed `/api/v1` prefix, built from the action rows the plugins declare.

Both still work. The legacy surface is not removed: it keeps every route and every
`endpoints.<path>` key exactly as before. New clients should be written against `/api/v1`.

Each surface has its own block, so "I only want the new API" is one line and not ~50:

```yaml
# config/plugins/restapi.yaml
DEFAULT:
  legacy:
    enabled: true             # false registers no legacy route at all (default: true)
  versioned:
    enabled: true             # false mounts no versioned route at all (default: true)
    versions: [v1]            # which versions mount; absent means [v1]
  endpoints:
    v1/servers:               # the row's key is 'v1/' + its path without the leading slash
      enabled: true           # false leaves that one route unregistered
      security:
        local: api_key        # optional: a policy may RAISE the class floor, never lower it
        trusted: api_key
        remote: jwt
    v1/servers/{server_name}/start:
      security:
        remote: jwt
```

`legacy.enabled: false` is read once per registration, so a `/reload` of the plugin re-reads it, and it
is logged once at INFO rather than once per route. It is decided before the per-endpoint check: with
the legacy surface off, no `endpoints.<path>` key can bring a single legacy route back.

The two switches are independent. `legacy.enabled: false` on its own leaves the versioned surface
exactly as it was; `versioned.enabled: false` on its own leaves every legacy route answering. Set
**both** to `false` and the app carries no route under `/api` at all — that needs no third key, it is
just the two.

`versioned.versions` names what is mounted: absent means `[v1]`, `[]` mounts nothing under the
versioned prefix (and says so at INFO), and a version this plugin does not know is logged at ERROR and
skipped while the known ones still mount.

What this does not do: a client pointed at a legacy path with the surface switched off gets a plain
`404`, exactly as it already does for a single route today's `endpoints.<path>.enabled: false` removes.
The switch removes routes; it does not answer with a redirect, a 410 or a hint that `/api/v1` exists.

> [!IMPORTANT]
> `security.default.local: none` does **not** open a v1 write. The effective requirement is
> `max(class floor, configured policy)`, so a `lifecycle` route such as
> `POST /api/v1/servers/{server_name}/stop` needs an API key even on loopback. Only `read` routes
> run keyless. The legacy routes keep their configured behaviour.

A legacy `endpoints` key never governs a v1 row: `/servers` is `servers` on the legacy surface and
`v1/servers` here. A legacy key that spells a v1 row's path is reported with a WARNING at mount time.
The routes, the auth order, the floors and the response envelope are documented in
[API Documentation](API.md#machine-api-v1).

> [!WARNING]
> Do NOT use a prefix if you work with the DCS Statistics Dasboard!


## RestAPI
The following commands are available through the API. For detailed parameter definitions, response models, and schemas, see [API Documentation](API.md).

| API | GET / POST | Parameters | Description |
|-----|------------|------------|-------------|
| /airbase | GET | server_name: string, airbase_name: string | Get information for a given airbase on a given server. |
| /airbase/atis | GET | server_name: string, airbase_name: string | Get ATIS information for an airbase on a given server. |
| /airbase/capture | POST | server_name: string, airbase_name: string, coalition: int | Capture the airbase. |
| /airbase/warehouse | GET | server_name: string, airbase_name: string | Get warehouse information for an airbase on a given server. |
| /airbase/warehouse/item | POST | server_name: string, airbase_name: string, item: string, value: int | Set warehouse item quantity for an airbase on a given server. |
| /airbases | GET | server_name: string | Get a listing of all airbases on a given server. |
| /convertCoordinates | GET | server_name: string, coordinates: string | Convert provided coordinate string into other formats. |
| /credits | POST | nick: string, [date: string \| None], [campaign: string \| None] | Get campaign credits for players |
| /current_server | GET | nick: string, [date: string \| None] | Server name a player is flying on |
| /events | GET | ucid: string, start_time: datetime, end_time: datetime, [event: string \| None], [init_type: string \| None], [offset: int \| None], [limit: int \| None] | Get mission events for players |
| /getuser | POST | [nick: string], [discord_id: string] | Get users by name |
| /greenieboard | POST | [date: string \| None], [server_name: string \| None] | Get a greenieboard |
| /highscore | GET | [server_name: string], [period: string], [limit: int] | Get highscore statistics for players |
| /instance/mission/load | POST | server_name: string, mission_name: string | Load a mission on a given server. |
| /instance/mission/pause | POST | server_name: string | Pause the mission on a given server. |
| /instance/mission/restart | POST | server_name: string, [run_extensions: bool], [use_orig: bool], [when_empty: bool] | Restart the mission on a given server. |
| /instance/mission/unpause | POST | server_name: string | Unpause the mission on a given server. |
| /instance/missions | GET | server_name: string | Return all missions for a given server. |
| /instance/restart | POST | server_name: string | Restart a server. |
| /instance/shutdown | POST | server_name: string, [force: bool], [maintenance: bool], [when_empty: bool] | Shut a server down (terminates the DCS process). |
| /instance/start | POST | server_name: string | Start a server. |
| /instance/stop | POST | server_name: string | Stop a server. |
| /leaderboard | GET | what: string, [order: string], [query: string \| None], [limit: int \| None], [offset: int \| None], [server_name: string \| None] | Get leaderbord information |
| /linkme | POST | discord_id: string, [force: bool] | Link your Discord account to your DCS account |
| /mission/bullseyes | GET | server_name: string | Get the bullseye coordinates for blue and red coalitions in the current mission. |
| /mission/drawings | GET | server_name: string | Get mission drawing objects grouped by drawing layer. |
| /mission/group | GET | server_name: string, coalition: string, group_name: string, [group_type: string \| None] | Get details for a single group in the current mission. |
| /mission/group/waypoints | GET | server_name: string, group_name: string, group_type: string | Get the lat/lon waypoints for a named group in the current mission. |
| /mission/groups | GET | server_name: string, coalition: string, [group_type: string \| None] | Get all groups in the currently running mission for a coalition. |
| /mission/unit | GET | server_name: string, unit_name: string | Get mission unit data including current position, loadout, navaids, and waypoints. |
| /mission/upload | POST | server_name: string, file: string, filename: string, load_after: bool | Upload a .miz mission file to the server. |
| /modulestats | POST | nick: string, [date: string \| None], [server_name: string \| None] | Get module statistics |
| /node/restart | POST | [node_name: string \| None], [force: bool] | Restart a node, or all nodes. The bot reloads its configuration. |
| /player_info | POST | nick: string, [date: string \| None], [server_name: string \| None] | Get player information |
| /player_squadrons | POST | nick: string, [date: string \| None] | List of player squadrons |
| /refuelings | GET | ucid: string, [module: string \| None], [tanker: string \| None], [start_time: datetime \| None], [end_time: datetime \| None] | Get refueling stats for players |
| /server_attendance | GET | [server_name: string] | Get detailed server attendance statistics |
| /servers | GET | [server_name: string \| None] | List all servers, the active mission (if any) and the active extensions |
| /serverstats | GET | [server_name: string] | List the statistics of a whole group |
| /squadron_credits | POST | name: string, [campaign: string] | Squadron campaign credits |
| /squadron_members | POST | name: string | List squadron members |
| /squadrons | GET | [limit: int], [offset: int] | List all squadrons and their roles |
| /stats | POST | nick: string, [date: string \| None], [server_name: string \| None], [last_session: bool \| None] | Get player statistics |
| /topkdr | GET | [limit: int], [offset: int], [server_name: string] | Get top KDR statistics for players |
| /topkills | GET | [limit: int], [offset: int], [server_name: string] | Get top kills statistics for players |
| /traps | POST | nick: string, [date: string \| None], [limit: int \| None], [offset: int \| None], [server_name: string \| None] | Get traps for players |
| /traps/img | GET | trap_id: int | Get trap image for a player |
| /trueskill | GET | [limit: int], [offset: int], [server_name: string] | Get TrueSkill:tm: statistics for players |
| /weaponpk | POST | nick: string, [date: string \| None], [server_name: string \| None] | Get PK statistics for all weapons of a specific players |

> [!NOTE]
> To get more detailled API documentation with test options, please enable debug in your WebService config and 
> access https://localhost:9876/docs.

## RestAPI v1

`/api/v1` serves 70 routes — 67 declared endpoint rows and 3 hand-written routes for the answers a row cannot carry. The parameters, the response envelope, the credential floors and the schema of every answer are documented in [API.md](API.md#machine-api-v1).

| Group | Method | Path | Parameters | Description |
|-------|--------|------|------------|-------------|
| Info | GET | /api/v1/servers |  | List every DCS server with its status and running mission. |
| Info | GET | /api/v1/servers/{server_name} | server_name: string | One server's status, mission, map, player count and its DCS inventory. |
| Info | GET | /api/v1/servers/{server_name}/extensions | server_name: string | A server's public extension render: name, version, value and the withheld count. |
| Info | GET | /api/v1/servers/{server_name}/players | server_name: string | The players sitting in a slot on a server, with the per-coalition seat counts. |
| Info | GET | /api/v1/servers/{server_name}/weather | server_name: string | The RUNNING mission's live weather: temperature, pressure, visibility, clouds and wind. |
| Servers | POST | /api/v1/servers/{server_name}/restart | server_name: string | Restart a RUNNING, PAUSED or STOPPED server. A SHUTDOWN one takes startup_server. |
| Servers | POST | /api/v1/servers/{server_name}/shutdown | server_name: string, [force: bool], [maintenance: bool] | Shut a RUNNING or PAUSED server down to SHUTDOWN. Ending its process instead is stop_server. |
| Servers | POST | /api/v1/servers/{server_name}/start | server_name: string, [mission: int \| string \| None] | Start a STOPPED server. A RUNNING or PAUSED one takes restart_server; a SHUTDOWN one takes startup_server. |
| Servers | POST | /api/v1/servers/{server_name}/startup | server_name: string, [modify_mission: bool], [use_orig: bool], [maintenance: bool], [preset: string \| object \| list[any] \| None], [preset_name: string \| None], [announce: bool], [mission: int \| string \| None] | Boot a SHUTDOWN server (the DCS-level Startup). A STOPPED one takes start_server. |
| Servers | POST | /api/v1/servers/{server_name}/stop | server_name: string | Stop a RUNNING or PAUSED server, ending its process. A DCS-level shutdown that keeps it registered is shutdown_server. |
| Nodes | POST | /api/v1/nodes/{node_name}/offline | node_name: string, [maintenance: bool] | Stop every in-service server of one node through the popup chain and mark them maintenance. |
| Nodes | POST | /api/v1/nodes/{node_name}/online | node_name: string, [clear_all: bool] | Revert exactly the maintenance an offline set and leave the starts to the scheduler. |
| Nodes | POST | /api/v1/nodes/{node_name}/restart | node_name: string, [force: bool] | Restart the bot process on one node; its DCS servers are separate processes and keep running through it. |
| Nodes | POST | /api/v1/nodes/{node_name}/shutdown | node_name: string, [force: bool] | Shut the bot process on one node down; nothing in this API can bring the node back. |
| Mission | GET | /api/v1/servers/{server_name}/mission | server_name: string | The mission currently running on a server. |
| Mission | GET | /api/v1/servers/{server_name}/mission/bullseyes | server_name: string | Both coalitions' bullseyes of the mission a server is running. |
| Mission | GET | /api/v1/servers/{server_name}/mission/drawings | server_name: string | The mission's drawing objects, grouped by drawing layer. |
| Mission | GET | /api/v1/servers/{server_name}/mission/groups | server_name: string, [coalition: string], [group_type: string] | Every group of one coalition in the running mission. |
| Mission | GET | /api/v1/servers/{server_name}/mission/groups/{group} | server_name: string, group: string, [coalition: string], [group_type: string] | One group of one coalition, with its units, its waypoints and its raw mission definition. |
| Mission | GET | /api/v1/servers/{server_name}/mission/groups/{group}/waypoints | server_name: string, group: string, [group_type: string] | The lat/lon waypoints of one group, ordered by the mission's own index. |
| Mission | POST | /api/v1/servers/{server_name}/mission/load | server_name: string, mission: string \| int, [modify_mission: bool], [use_orig: bool], [expected_name: string], [preset: string \| object \| list[any] \| None], [preset_name: string \| None], [announce: bool] | Load a specific mission on a server. |
| Mission | POST | /api/v1/servers/{server_name}/mission/pause | server_name: string | Pause the running mission on a server. |
| Mission | POST | /api/v1/servers/{server_name}/mission/restart | server_name: string, [modify_mission: bool], [use_orig: bool] | Restart the current mission on a server. |
| Mission | POST | /api/v1/servers/{server_name}/mission/rotate | server_name: string, [modify_mission: bool], [use_orig: bool] | Rotate to the next mission in the server's rotation. |
| Mission | GET | /api/v1/servers/{server_name}/mission/units/{unit} | server_name: string, unit: string | One unit's state: position, loadout, navaids, waypoints and the pilot flying it. |
| Mission | POST | /api/v1/servers/{server_name}/mission/unpause | server_name: string | Unpause the paused mission on a server. |
| Mission | GET | /api/v1/servers/{server_name}/mission/weather | server_name: string, [mission: int \| string], [original: bool] | The mission FILE's weather as a MizEdit preset document, not live weather — /servers/{server_name}/weather is the live read. |
| Mission | GET | /api/v1/servers/{server_name}/missions | server_name: string | A server's configured missions, its rotation state and the 1-based active index. |
| Mission | POST | /api/v1/servers/{server_name}/missions | server_name: string, [file: string \| None], [filename: string \| None], [load_after: bool \| None] | Upload a .miz mission to a server, replacing one of the same name. |
| Airbase | GET | /api/v1/servers/{server_name}/airbases | server_name: string | Every airbase of the mission a server is running. |
| Airbase | GET | /api/v1/servers/{server_name}/airbases/{airbase_name} | server_name: string, airbase_name: string | One airbase's information, with its MGRS grid and magnetic variation. |
| Airbase | GET | /api/v1/servers/{server_name}/airbases/{airbase_name}/atis | server_name: string, airbase_name: string | An airbase's ATIS: wind, pressure, clouds, visibility and the active runways. |
| Airbase | POST | /api/v1/servers/{server_name}/airbases/{airbase_name}/capture | server_name: string, airbase_name: string, coalition: int | Capture an airbase for a coalition. |
| Airbase | GET | /api/v1/servers/{server_name}/airbases/{airbase_name}/warehouse | server_name: string, airbase_name: string | An airbase's warehouse stock, with its unlimited flags. |
| Airbase | PUT | /api/v1/servers/{server_name}/airbases/{airbase_name}/warehouse/{item} | server_name: string, airbase_name: string, item: string, value: int | Set one warehouse item's count on an airbase. |
| Statistics | GET | /api/v1/leaderboard | [metric: string], [period: string], [sort: string], [direction: string], [server_name: string], [offset: int], [limit: int] | The fleet's rankings: one metric per board, one bounded page at a time. |
| Statistics | GET | /api/v1/players | [nick: string], [ucid: string], [discord_id: string], [at: string], [limit: int], [offset: int] | Find players by name, UCID or Discord link — one selector is required. |
| Statistics | GET | /api/v1/players/{ucid} | ucid: string | One player's profile and per-server break-down. |
| Statistics | GET | /api/v1/players/{ucid}/credits | ucid: string, [campaign: string] | One player's credits in a campaign, with the squadrons' split of it. |
| Statistics | GET | /api/v1/players/{ucid}/events | ucid: string, [start_time: string], [end_time: string], [event: string], [type: string], [limit: int], [offset: int] | One player's rows of the combat log, in a time window. |
| Statistics | GET | /api/v1/players/{ucid}/modules | ucid: string, [period: string] | One player's rows per airframe over a period. |
| Statistics | GET | /api/v1/players/{ucid}/progress | ucid: string, [period: string] | One player's flights over time, with the return rate and K/D — over the fleet, not one server. |
| Statistics | GET | /api/v1/players/{ucid}/refuelings | ucid: string, [module: string], [tanker: string] | One player's air-to-air refuellings per airframe and tanker. |
| Statistics | GET | /api/v1/players/{ucid}/server | ucid: string | The server one player is flying on right now. |
| Statistics | GET | /api/v1/players/{ucid}/sorties | ucid: string, [server_name: string], [start_time: string], [end_time: string], [limit: int], [offset: int] | One player's completed sorties, newest first, reconstructed from the event stream. |
| Statistics | GET | /api/v1/players/{ucid}/squadrons | ucid: string | The squadrons one player is on. |
| Statistics | GET | /api/v1/players/{ucid}/standing | ucid: string, [period: string] | Where one player stands in the fleet's K/D cohort, with the band cuts — over the fleet, not one server. |
| Statistics | GET | /api/v1/players/{ucid}/stats | ucid: string, [period: string], [server_name: string] | One player's statistics over a period, over the fleet or one server. |
| Statistics | GET | /api/v1/players/{ucid}/traps | ucid: string, [limit: int], [offset: int] | One player's carrier passes, newest first, one page at a time. |
| Statistics | GET | /api/v1/players/{ucid}/traps/{trap_id}/image | ucid: string, trap_id: int | The recorded image of one player's carrier pass. |
| Statistics | GET | /api/v1/players/{ucid}/weapons | ucid: string, [period: string] | One player's weapon employment and PK over a period. |
| Statistics | GET | /api/v1/squadrons |  | Every squadron with its figures, its command posts and its roster size. |
| Statistics | GET | /api/v1/squadrons/{squadron_id} | squadron_id: string | One squadron: its standing and its roster. |
| Statistics | GET | /api/v1/squadrons/{squadron_id}/credits | squadron_id: string, [campaign: string] | One squadron's credit split in a campaign. |
| Statistics | GET | /api/v1/squadrons/{squadron_id}/members | squadron_id: any | One squadron's roster. |
| Statistics | GET | /api/v1/stats | [server_name: string] | The community's headline figures over the fleet or one server. |
| Statistics | GET | /api/v1/stats/activity | [server_name: string], [window: string] | Playtime, pilots and sorties per ISO week over the fleet or one server. |
| Statistics | GET | /api/v1/stats/aircraft | [server_name: string], [limit: int] | The most-flown airframes of the fleet or one server, by playtime. |
| Statistics | GET | /api/v1/stats/carriers | [server_name: string], [airframe: string] | The carrier board: every pilot's record and one column per pass. |
| Statistics | GET | /api/v1/stats/carriers/{ucid} | ucid: string, [server_name: string], [offset: int] | One pilot's carrier record, one page of passes at a time. |
| Statistics | GET | /api/v1/stats/hours | [server_name: string] | Flight time by UTC hour of day and by ISO weekday. |
| Replays | GET | /api/v1/replays | [pilot: string], [server_name: string], [date_from: string], [date_to: string], [offset: int], [limit: int] | One page of the replay index, newest first. |
| Replays | GET | /api/v1/replays/pilots | [query: string], [limit: int] | Pilot names the recordings carry, for the index's filter. |
| Replays | GET | /api/v1/replays/{recording_id} | recording_id: string | One recording and the aircraft it carries. |
| Replays | GET | /api/v1/replays/{recording_id}/download | recording_id: string, [flight: string] | One recording's file, or one flight trimmed out of it. |
| Logs | GET | /api/v1/nodes/{node_name}/logs | node_name: string | The bot log files of one node, newest first. |
| Logs | GET | /api/v1/nodes/{node_name}/logs/{file} | node_name: string, file: string, [contains: list[string] \| None], [level: string \| None], [since: string \| None], [until: string \| None], [lines: int], [tail: bool], [cursor: string \| None] | The entries of one bot log file of a node, filtered, bounded and resumable. |
| Logs | GET | /api/v1/servers/{server_name}/logs | server_name: string | The DCS log files of one server, newest first. |
| Logs | GET | /api/v1/servers/{server_name}/logs/{file} | server_name: string, file: string, [contains: list[string] \| None], [level: string \| None], [since: string \| None], [until: string \| None], [lines: int], [tail: bool], [cursor: string \| None] | The entries of one DCS log file of a server, filtered, bounded and resumable. |
| Utilities | GET | /api/v1/utilities/coordinates | [value: string], [server: string] | One coordinate in every form the bot produces, measured in a running server's own DCS. |

## New Features

### Weather Information
The `/servers` endpoint now includes real-time weather data for running DCS servers:
```json
{
  "weather": {
    "temperature": 16.0,
    "wind_speed": 0.968,
    "wind_direction": 290,
    "pressure": 765.0,
    "visibility": 5000,
    "clouds_base": 0,
    "clouds_density": 0,
    "precipitation": 0,
    "fog_enabled": false,
    "dust_enabled": false
  }
}
```

### Server Attendance Statistics
The `/server_attendance` endpoint provides comprehensive server attendance analytics:

- **Server attendance statistics**: Current active players, unique players, total playtime hours, and Discord member engagement for different time periods (24h, 7d, 30d)
- **Top statistics**: Most popular theatres, missions, and modules by playtime and usage
- **Daily trends**: Daily unique player counts for the last 7 days to analyze server activity patterns
- **Combat statistics**: Total sorties, kills, deaths, and PvP statistics from mv_serverstats

**Global statistics (no parameters):**
```bash
GET /server_attendance
```

**Server-specific statistics (using DCS server name):**
```bash
GET /server_attendance?server_name=VEAF (www.veaf.org) [fr] - Private Foothold 2
```

**Server-specific statistics (using instance alias):**
```bash
GET /server_attendance?server_name=foothold2_server
```

**Response example:**
```json
{
  "current_players": 8,
  "unique_players_24h": 15,
  "total_playtime_hours_24h": 45.5,
  "discord_members_24h": 12,
  "unique_players_7d": 35,
  "total_playtime_hours_7d": 180.2,
  "discord_members_7d": 28,
  "unique_players_30d": 85,
  "total_playtime_hours_30d": 720.8,
  "discord_members_30d": 65,
  "daily_trend": [
    {"date": "2025-12-24", "unique_players": 15},
    {"date": "2025-12-25", "unique_players": 18}
  ]
}
```

### Server Name Resolution
All endpoints that accept a `server_name` parameter now support both server naming conventions seamlessly:
- **Instance alias**: `foothold2_server` (from nodes.yaml configuration)
- **DCS server name**: `VEAF (www.veaf.org) [fr] - Private Foothold 2` (from servers.yaml configuration)

The resolution is handled transparently by the `get_resolved_server()` method, which:
1. Checks if the provided name is already a full DCS server name
2. If not, searches instance aliases and returns the corresponding DCS server name
3. Returns both the resolved name and server object for use in endpoints

This approach ensures consistent behavior across all endpoints while maintaining simple, readable SQL construction patterns.
