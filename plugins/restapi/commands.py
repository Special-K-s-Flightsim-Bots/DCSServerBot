import asyncio
import hmac
import ipaddress
import jwt
import os
import psycopg
import re
import secrets

from core import (Plugin, DEFAULT_TAG, Side, DataObjectFactory, utils, Status, ServiceRegistry, ServiceProxy,
                  PluginInstallationError, Server, async_cache, const, PluginRequiredError)
from core.actions import ActionContext, call_action
from datetime import datetime, timedelta, timezone
from fastapi import (FastAPI, APIRouter, Form, Query, HTTPException, Depends, File, UploadFile, Response,
                     BackgroundTasks)
from fastapi.security import APIKeyHeader, HTTPBearer, HTTPAuthorizationCredentials
from pathlib import Path
from starlette.requests import Request
from types import SimpleNamespace
from typing import Any, Literal, cast, TYPE_CHECKING, Callable

from plugins.creditsystem.squadron import Squadron
from plugins.userstats.filter import StatisticsFilter, PeriodFilter
from plugins.admin.actions import DCS_UPDATE_REFUSAL
from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row
from services.bot import DCSServerBot
from services.servicebus import ServiceBus
from services.webservice import WebService, site_reads
from services.webservice.registry import exclude_router, include_router_counted

from core.utils.yaml_helper import new_yaml

if TYPE_CHECKING:
    from plugins.srs.commands import SRS

from .links import enforce_reach, link_reach, match_key, parse_links
from .models import (StatsCommunity, StatsActivity, StatsHours, StatsAircraft, StatsLeaderboard, StatsPilot,
                     StatsCarrierBoard, StatsCarrierRecord, StatsSquadron, StatsSquadronDetail)
from .models import (
    TopKill,
    ServerInfo,
    SquadronInfo,
    Trueskill,
    Highscore,
    UserEntry,
    WeaponPK,
    PlayerStats,
    CampaignCredits,
    TrapEntry,
    GreenieboardEntry,
    GreenieboardResponse,
    SquadronCampaignCredit,
    LinkMeResponse,
    ServerStats,
    PlayerInfo,
    PlayerSquadron,
    LeaderBoard,
    ModuleStats,
    PlayerEntry,
    WeatherInfo,
    ServerAttendanceStats,
    AirbasesResponse,
    AirbaseInfoResponse,
    AirbaseAtisResponse,
    AirbaseWarehouseResponse,
    AirbaseSetWarehouseItemResponse,
    AirbaseCaptureResponse,
    ConvertCoordinates,
    MissionRestartResponse,
    MissionLoadResponse,
    MissionPauseResponse,
    MissionUnpauseResponse,
    MissionsResponse,
    ServerStartResponse,
    ServerStopResponse,
    ServerRestartResponse,
    ServerShutdownResponse,
    NodeRestartResponse,
    MissionUploadResponse,
    GroupWaypointsResponse,
    MissionGroupResponse,
    MissionGroupsResponse,
    MissionBullseyesResponse,
    MissionDrawingsResponse,
    MissionUnitResponse,
    EventEntry, RefuelingEntry
)

app: FastAPI | None = None

# Bit field constants
BIT_USER_LINKED = 1
BIT_LINK_IN_PROGRESS = 2
BIT_FORCE_OPERATION = 4


class RestAPI(Plugin):

    def __init__(self, bot: DCSServerBot):
        super().__init__(bot)
        if not os.path.exists(os.path.join(self.node.config_dir, 'services', 'webservice.yaml')):
            raise PluginInstallationError(plugin=self.plugin_name, reason="WebService is not configured")

        self.web_service: WebService | None = None
        self.app: FastAPI | None = None
        self.router: APIRouter | None = None
        #: what this instance's include appended to the app — the only thing an unload can remove
        self._included: list[Any] = []

    async def cog_load(self) -> None:
        await super().cog_load()
        asyncio.create_task(self.init_webservice())

    async def cog_unload(self) -> None:
        # remove exactly what the include appended: the router's own routes never reach app.routes,
        # so the old handlers (with the old keys) would keep answering after a reload
        if self.app and self._included:
            exclude_router(self.app, self._included)
            self._included = []
        await super().cog_unload()

    async def migrate(self, new_version: str, conn: psycopg.AsyncConnection | None = None) -> None:
        if new_version == '1.5':
            config = os.path.join(self.node.config_dir, 'plugins', f'{self.plugin_name}.yaml')
            if not os.path.exists(config):
                return
            data = new_yaml().load(Path(config).read_text(encoding='utf-8'))
            api_key = data.get(DEFAULT_TAG, {}).pop('api_key', None)
            if api_key:
                data[DEFAULT_TAG]['auth'] = {
                    "api_key": api_key
                }
                with Path(config).open(mode='w', encoding='utf-8') as outfile:
                    new_yaml().dump(data, outfile)

    async def init_webservice(self):
        # give the webservice 10 seconds to launch on master switches
        for i in range(0, 10):
            self.web_service = ServiceRegistry.get(WebService)
            if isinstance(self.web_service, ServiceProxy):
                return
            if self.web_service and self.web_service.is_running():
                break
            await asyncio.sleep(1)
        else:
            self.log.error(f"  - {self.__cog_name__}: WebService is not running, aborted.")
            return
        self.log.debug(f"   - {self.__cog_name__}: WebService is running")
        self.app = self.web_service.app
        # also, wait for the bot before exposing API endpoints
        await self.bot.wait_until_ready()
        if self.app:
            self.register_routes()
        else:
            self.log.error(f"  - {self.__cog_name__}: WebService is not available, aborted.")
            return

    def register_routes(self):
        prefix = self.locals.get(DEFAULT_TAG, {}).get('prefix', '')
        if prefix and not prefix.startswith('/'):
            prefix = '/' + prefix

        default_config = self.locals.get(DEFAULT_TAG, {})
        auth_config = default_config.get('auth', {})
        api_key = auth_config.get("api_key")
        jwt_info = auth_config.get("jwt")
        jwt_links = parse_links(jwt_info)
        if jwt_info:
            jwt_client = jwt.PyJWKClient(jwt_info['jwks_url'])
        security_config = default_config.get('security', {})
        default_security = security_config.get('default', {
            "local": "none",
            "trusted": "api_key",
            "remote": "jwt"
        })
        trusted_networks = [
            ipaddress.ip_network(network)
            for network in security_config.get('trusted', [
                "10.0.0.0/8",
                "172.16.0.0/12",
                "192.168.0.0/16",
                "fc00::/7"
            ])
        ]

        api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
        bearer_scheme = HTTPBearer(auto_error=False)

        auth_rank = {
            "none": 0,
            "api_key": 1,
            "jwt": 2,
            "disabled": 3
        }

        def get_request_ip(request: Request) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
            if not request.client:
                return None

            try:
                return ipaddress.ip_address(request.client.host)
            except ValueError:
                return None

        def get_request_scope(request: Request) -> str:
            client_ip = get_request_ip(request)
            if not client_ip:
                return "remote"

            if client_ip.is_loopback:
                return "local"

            if any(client_ip in network for network in trusted_networks):
                return "trusted"

            return "remote"

        async def verify_token(token: str) -> dict[str, Any] | None:
            try:
                header = jwt.get_unverified_header(token)
                kid = header.get("kid")

                if not kid:
                    return None

                signing_key = await asyncio.to_thread(jwt_client.get_signing_key, kid)

                if not signing_key:
                    self.log.error("RestAPI: No signing key provided!")
                    return None

                data = jwt.decode(
                    token,
                    signing_key.key,
                    algorithms=[signing_key.algorithm_name],
                    audience='dcssb',
                    leeway=10
                )

                link = match_key(jwt_links, data.get('key'))
                if not link:
                    self.log.error("RestAPI: Signing key does not match!")
                    return None

                data['_reach'] = await link_reach(self.bot, link)
                return data

            except Exception as ex:
                self.log.exception(ex)
                return None

        async def get_authenticated_scheme(
                request: Request,
                credentials: HTTPAuthorizationCredentials | None,
                provided_api_key: str | None,
        ) -> str | None:
            if jwt_links and credentials and credentials.scheme == "Bearer":
                payload = await verify_token(credentials.credentials)

                if payload:
                    request.state.auth_scheme = "jwt"
                    request.state.jwt_token = credentials.credentials
                    request.state.server_reach = payload.pop('_reach')
                    request.state.jwt_payload = payload
                    return "jwt"

            if api_key and provided_api_key and hmac.compare_digest(provided_api_key, str(api_key)):
                request.state.auth_scheme = "api_key"
                return "api_key"

            return None

        def get_required_auth_level(endpoint: str, scope: str, min_auth: str = "none") -> str:
            endpoint_security = self.get_endpoint_config(endpoint).get('security', {})
            if scope in endpoint_security:
                required_level = endpoint_security[scope]
            else:
                # an endpoint without its own rule never falls below its minimum (logs carry player data)
                required_level = default_security.get(scope, "jwt")
                if required_level in auth_rank and auth_rank[required_level] < auth_rank[min_auth]:
                    required_level = min_auth

            if required_level not in auth_rank:
                self.log.warning(
                    f"Invalid REST API auth level '{required_level}' for endpoint '{endpoint}' and scope '{scope}'. "
                    f"Falling back to 'jwt'."
                )
                return "jwt"

            return required_level

        def auth_dependency(endpoint: str, min_auth: str = "none"):
            async def auth(
                    request: Request,
                    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
                    provided_api_key: str | None = Depends(api_key_header),
            ):
                scope = get_request_scope(request)
                required_level = get_required_auth_level(endpoint, scope, min_auth)

                if required_level == 'disabled':
                    raise HTTPException(
                        status_code=404,
                        detail=f"Not found."
                    )

                request.state.auth_scope = scope
                request.state.required_auth_level = required_level
                request.state.server_reach = None

                if required_level == "none":
                    request.state.auth_scheme = "none"
                    return

                provided_scheme = await get_authenticated_scheme(request, credentials, provided_api_key)

                if provided_scheme and auth_rank[provided_scheme] >= auth_rank[required_level]:
                    enforce_reach(request, endpoint, request.state.server_reach, self.resolve_server_name)
                    return

                raise HTTPException(
                    status_code=403,
                    detail=f"Invalid authentication"
                )

            return auth

        self.router = APIRouter(prefix=prefix)
        if not self.router:
            return

        def add_secured_api_route(
                path: str,
                endpoint: Callable[..., Any],
                *,
                methods: list[str],
                response_model: Any = None,
                description: str = "",
                summary: str = "",
                tags: list[str] | None = None,
                min_auth: str = "none"
        ):
            endpoint_config_key = path.lstrip("/")
            # only register enabled endpoints
            if self.get_config().get('endpoints', {}).get(endpoint_config_key, {}).get('enabled', True):
                self.router.add_api_route(
                    path,
                    endpoint,
                    methods=methods,
                    response_model=response_model,
                    description=description,
                    summary=summary,
                    tags=tags,
                    dependencies=[Depends(auth_dependency(endpoint_config_key, min_auth))]
                )

        ## Airbase Routes
        add_secured_api_route(
            "/airbases", self.airbases,
            methods=["GET"],
            response_model=AirbasesResponse,
            description="Get a listing of all airbases on a given server.",
            summary="Airbases Listing",
            tags=["Airbase"]
        )

        add_secured_api_route(
            "/airbase", self.airbase_info,
            methods=["GET"],
            response_model = AirbaseInfoResponse,
            description="Get information for a given airbase on a given server.",
            summary="Airbase Information",
            tags=["Airbase"]
        )
        add_secured_api_route(
            "/airbase/atis", self.airbase_atis,
            methods=["GET"],
            response_model=AirbaseAtisResponse,
            description="Get ATIS information for an airbase on a given server.",
            summary="Airbase ATIS",
            tags=["Airbase"]
        )
        add_secured_api_route(
            "/airbase/warehouse", self.airbase_warehouse,
            methods=["GET"],
            response_model = AirbaseWarehouseResponse,
            description="Get warehouse information for an airbase on a given server.",
            summary="Airbase Warehouse",
            tags=["Airbase"]
        )
        add_secured_api_route(
            "/airbase/warehouse/item", self.set_warehouse_item,
            methods=["POST"],
            response_model=AirbaseSetWarehouseItemResponse,
            description="Set warehouse item quantity for an airbase on a given server.",
            summary="Set Quantity of an Airbase Warehouse Item",
            tags=["Airbase"]
        )
        add_secured_api_route(
            "/airbase/capture", self.capture_airbase,
            methods=["POST"],
            response_model = AirbaseCaptureResponse,
            description="Capture the airbase.",
            summary="Airbase Information",
            tags=["Airbase"]
        )
        
        ## Info Routes
        add_secured_api_route(
            "/serverstats", self.serverstats,
            methods = ["GET"],
            response_model = ServerStats,
            description = "List the statistics of a whole group",
            summary = "Server Statistics",
            tags = ["Info"]
        )
        add_secured_api_route(
            "/server_attendance", self.server_attendance,
            methods = ["GET"],
            response_model = ServerAttendanceStats,
            description = "Get detailed server attendance statistics",
            summary = "Server Attendance Statistics", 
            tags = ["Info"]
        )
        add_secured_api_route(
            "/servers", self.servers,
            methods = ["GET"],
            response_model = list[ServerInfo],
            description = "List all servers, the active mission (if any) and the active extensions",
            summary = "Server list",
            tags = ["Info"]
        )
        add_secured_api_route(
            "/squadrons", self.squadrons,
            methods = ["GET"],
            response_model = list[SquadronInfo],
            description = "List all squadrons and their roles",
            summary = "Squadron list",
            tags = ["Info"]
        )
        add_secured_api_route(
            "/squadron_members", self.squadron_members,
            methods = ["POST"],
            response_model = list[UserEntry],
            description = "List squadron members",
            summary = "Squadron Members",
            tags = ["Info"]
        )
        add_secured_api_route(
            "/getuser", self.getuser,
            methods = ["POST"],
            response_model = list[UserEntry],
            description = "Get users by name",
            summary = "User list",
            tags = ["Info"]
        )
        add_secured_api_route(
            "/linkme", self.linkme,
            methods=["POST"],
            response_model=LinkMeResponse,
            description="Link your Discord account to your DCS account",
            summary="Link Discord to DCS",
            tags=["Info"]
        )
        add_secured_api_route(
            "/current_server", self.current_server,
            methods = ["GET"],
            response_model = str | None,
            description = "Server name a player is flying on",
            summary = "Current Server",
            tags = ["Info"]
        )
        add_secured_api_route(
            "/player_squadrons", self.player_squadrons,
            methods = ["POST"],
            response_model = list[PlayerSquadron],
            description = "List of player squadrons",
            summary = "Player Squadrons",
            tags = ["Info"]
        )

        ## Statistics Routes
        add_secured_api_route(
            "/leaderboard", self.leaderboard,
            methods = ["GET"],
            response_model = LeaderBoard,
            description = "Get leaderbord information",
            summary = "Leaderboard",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/topkills", self.topkills,
            methods = ["GET"],
            response_model = list[TopKill],
            description = "Get top kills statistics for players",
            summary = "Top Kills",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/topkdr", self.topkdr,
            methods = ["GET"],
            response_model = list[TopKill],
            description = "Get top KDR statistics for players",
            summary = "Top KDR",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/trueskill", self.trueskill,
            methods = ["GET"],
            response_model = list[Trueskill],
            description = "Get TrueSkill:tm: statistics for players",
            summary = "TrueSkill:tm:",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/weaponpk", self.weaponpk,
            methods = ["POST"],
            response_model = list[WeaponPK],
            description = "Get PK statistics for all weapons of a specific players",
            summary = "Weapon PK",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/stats", self.stats,
            methods = ["POST"],
            response_model = PlayerStats,
            description = "Get player statistics",
            summary = "Player Statistics",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/modulestats", self.modulestats,
            methods = ["POST"],
            response_model = list[ModuleStats],
            description = "Get module statistics",
            summary = "Module Statistics",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/player_info", self.player_info,
            methods = ["POST"],
            response_model = PlayerInfo,
            description = "Get player information",
            summary = "Player Information",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/highscore", self.highscore,
            methods = ["GET"],
            response_model = Highscore,
            description = "Get highscore statistics for players",
            summary = "Highscore",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/traps", self.traps,
            methods = ["POST"],
            response_model = list[TrapEntry],
            description = "Get traps for players",
            summary = "Carrier Traps",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/traps/img", self.traps_image,
            methods = ["GET"],
            response_model = bytes,
            description = "Get trap image for a player",
            summary = "Carrier Trap Image",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/greenieboard", self.greenieboard,
            methods = ["POST"],
            response_model = GreenieboardResponse,
            description = "Get a greenieboard",
            summary = "GreenieBoard",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/events", self.events,
            methods = ["GET"],
            response_model = list[EventEntry],
            description = "Get mission events for players",
            summary = "Mission Events",
            tags = ["Statistics"]
        )
        add_secured_api_route(
            "/refuelings", self.refuelings,
            methods = ["GET"],
            response_model = list[RefuelingEntry],
            description = "Get refueling stats for players",
            summary = "Refueling Stats",
            tags = ["Statistics"]
        )

        ## Credits routes
        add_secured_api_route(
            "/credits", self.credits,
            methods = ["POST"],
            response_model = CampaignCredits,
            description = "Get campaign credits for players",
            summary = "Campaign Credits",
            tags = ["Credits"]
        )
        add_secured_api_route(
            "/squadron_credits", self.squadron_credits,
            methods = ["POST"],
            response_model = SquadronCampaignCredit,
            description = "Squadron campaign credits",
            summary = "Squadron Credits",
            tags = ["Credits"]
        )

        ## Helper routes
        add_secured_api_route(
            "/convertCoordinates", self.convertCoordinates,
            methods = ["GET"],
            response_model = ConvertCoordinates,
            description = "Convert provided coordinate string into other formats.",
            summary = "Converts the provided coordinate into multiple formats.",
            tags = ["Utilities"]
        )
        add_secured_api_route(
            "/mission/group/waypoints", self.group_waypoints,
            methods=["GET"],
            response_model=GroupWaypointsResponse,
            description="Get the lat/lon waypoints for a named group in the current mission.",
            summary="Group Waypoints",
            tags=["Utilities"]
        )
        add_secured_api_route(
            "/mission/group", self.mission_group,
            methods=["GET"],
            response_model=MissionGroupResponse,
            description="Get details for a single group in the current mission.",
            summary="Mission Group",
            tags=["Utilities"]
        )
        add_secured_api_route(
            "/mission/groups", self.mission_groups,
            methods=["GET"],
            response_model=MissionGroupsResponse,
            description="Get all groups in the currently running mission for a coalition.",
            summary="Mission Groups",
            tags=["Utilities"]
        )
        add_secured_api_route(
            "/mission/bullseyes", self.mission_bullseyes,
            methods=["GET"],
            response_model=MissionBullseyesResponse,
            description="Get the bullseye coordinates for blue and red coalitions in the current mission.",
            summary="Mission Bullseyes",
            tags=["Utilities"]
        )
        add_secured_api_route(
            "/mission/drawings", self.mission_drawings,
            methods=["GET"],
            response_model=MissionDrawingsResponse,
            description="Get mission drawing objects grouped by drawing layer.",
            summary="Mission Drawings",
            tags=["Utilities"]
        )
        add_secured_api_route(
            "/mission/unit", self.mission_unit,
            methods=["GET"],
            response_model=MissionUnitResponse,
            description="Get mission unit data including current position, loadout, navaids, and waypoints.",
            summary="Mission Unit",
            tags=["Utilities"]
        )

        ## Instance routes
        add_secured_api_route(
            "/instance/start", self.instance_start,
            methods = ["POST"],
            response_model = ServerStartResponse,
            description = "Start a server.",
            summary = "Start a server instance.",
            tags = ["Instance Control"]
        )
        add_secured_api_route(
            "/instance/stop", self.instance_stop,
            methods = ["POST"],
            response_model = ServerStopResponse,
            description = "Stop a server.",
            summary = "Stop a server instance.",
            tags = ["Instance Control"]
        )
        add_secured_api_route(
            "/instance/restart", self.instance_restart,
            methods = ["POST"],
            response_model = ServerRestartResponse,
            description = "Restart a server.",
            summary = "Restart a server instance.",
            tags = ["Instance Control"]
        )
        add_secured_api_route(
            "/instance/shutdown", self.instance_shutdown,
            methods = ["POST"],
            response_model = ServerShutdownResponse,
            description = "Shut a server down (terminates the DCS process).",
            summary = "Shut down a server instance.",
            tags = ["Instance Control"]
        )

        # Node routes
        add_secured_api_route(
            "/node/restart", self.node_restart,
            methods = ["POST"],
            response_model = NodeRestartResponse,
            description = "Restart a node, or all nodes. The bot reloads its configuration.",
            summary = "Restart a node.",
            tags = ["Node Control"]
        )

        ## Mission routes
        add_secured_api_route(
            "/instance/missions", self.instance_missions,
            methods = ["GET"],
            response_model = MissionsResponse,
            description = "Return all missions for a given server.",
            summary = "Mission listing for a server instance.",
            tags = ["Mission Control"]
        )
        add_secured_api_route(
            "/instance/mission/pause", self.instance_mission_pause,
            methods = ["POST"],
            response_model = MissionPauseResponse,
            description = "Pause the mission on a given server.",
            summary = "Pause mission for a server instance.",
            tags = ["Mission Control"]
        )
        add_secured_api_route(
            "/instance/mission/unpause", self.instance_mission_unpause,
            methods = ["POST"],
            response_model = MissionUnpauseResponse,
            description = "Unpause the mission on a given server.",
            summary = "Unpause mission for a server instance.",
            tags = ["Mission Control"]
        )
        add_secured_api_route(
            "/instance/mission/restart", self.instance_mission_restart,
            methods = ["POST"],
            response_model = MissionRestartResponse,
            description = "Restart the mission on a given server.",
            summary = "Restart mission for a server instance.",
            tags = ["Mission Control"]
        )
        add_secured_api_route(
            "/instance/mission/load", self.instance_mission_load,
            methods = ["POST"],
            response_model = MissionLoadResponse,
            description = "Load a mission on a given server.",
            summary = "Load mission for a server instance.",
            tags = ["Mission Control"]
        )
        add_secured_api_route(
            "/mission/upload", self.mission_upload,
            methods=["POST"],
            response_model=MissionUploadResponse,
            description="Upload a .miz mission file to the server.",
            summary="Upload mission file",
            tags=["Mission"]
        )

        ## Site statistics routes: the figures the bot computes for its public site, over all the
        # servers or one of them. They carry pilot names and UCIDs, so they need at least an API key, even
        # on the loopback interface, unless the endpoint has its own security rule
        add_secured_api_route(
            "/stats/community", self.stats_community,
            methods = ["GET"],
            response_model = StatsCommunity,
            description = "Headline figures of the community: pilots, playtime, sessions, sorties, missions, "
                          "pilots active this week and last week.",
            summary = "Community totals.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/activity", self.stats_activity,
            methods = ["GET"],
            response_model = StatsActivity,
            description = "Playtime, pilots and sorties per ISO week over a window (30d, 90d, 1y or all).",
            summary = "Weekly activity.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/hours", self.stats_hours,
            methods = ["GET"],
            response_model = StatsHours,
            description = "Flight time by UTC hour of day and by ISO weekday.",
            summary = "Activity by hour and weekday.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/aircraft", self.stats_aircraft,
            methods = ["GET"],
            response_model = StatsAircraft,
            description = "The most flown airframes by playtime, with how many times each was boarded.",
            summary = "Most flown airframes.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/leaderboard", self.stats_leaderboard,
            methods = ["GET"],
            response_model = StatsLeaderboard,
            description = "One page of the leaderboard of a metric over a period, sortable by any column.",
            summary = "Leaderboard.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/pilot", self.stats_pilot,
            methods = ["GET"],
            response_model = StatsPilot,
            description = "One pilot by UCID: profile, K/D standing in the period and flights over time.",
            summary = "Pilot statistics.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/carrier", self.stats_carrier,
            methods = ["GET"],
            response_model = StatsCarrierBoard,
            description = "The carrier board: every pilot's trap record and their passes, one column per trap.",
            summary = "Carrier board.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/carrier/pilot", self.stats_carrier_pilot,
            methods = ["GET"],
            response_model = StatsCarrierRecord,
            description = "One pilot's carrier record: totals, one page of traps and the achievements.",
            summary = "Carrier record of a pilot.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/squadrons", self.stats_squadrons,
            methods = ["GET"],
            response_model = list[StatsSquadron],
            description = "Every squadron with its roster size, active members, campaign points and rating.",
            summary = "Squadrons.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )
        add_secured_api_route(
            "/stats/squadron", self.stats_squadron,
            methods = ["GET"],
            response_model = StatsSquadronDetail,
            description = "One squadron: its row, its rank, its roster with each member's figures and its "
                          "credit split.",
            summary = "Squadron detail.",
            tags = ["Site Statistics"],
            min_auth = "api_key"
        )

        if self._included:
            exclude_router(self.app, self._included)
        self._included = include_router_counted(self.app, self.router)

    def get_endpoint_config(self, endpoint: str):
        return self.get_config().get('endpoints', {}).get(endpoint, {})

    # Start a server based on the provided name.
    # Endpoint:   /instance/start
    # Method:     [POST]
    # Params:     - server_name   [required]
    async def instance_start(self, server_name: str = Query(...)):
        """Start a server."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status != Status.STOPPED:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not stopped.")

        try:
            await server.start()
            return {
                "status": "success",
                "message": f"Server '{resolved_server_name}' started."
            }
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout while starting server.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to start server: {str(ex)}")

    # Stop a server based on the provided name.
    # Endpoint:   /instance/stop
    # Method:     [POST]
    # Params:     - server_name   [required]
    async def instance_stop(self, server_name: str = Query(...)):
        """Stop a server."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not running or paused.")

        try:
            await server.stop()
            return {
                "status": "success",
                "message": f"Server '{resolved_server_name}' stopped."
            }
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout while stopping server.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to stop server: {str(ex)}")

    # Restart a server based on the provided name.
    # Endpoint:   /instance/restart
    # Method:     [POST]
    # Params:     - server_name   [required]
    async def instance_restart(self, server_name: str = Query(...)):
        """Restart a server."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED, Status.STOPPED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is in {server.status.name} state.")

        try:
            if server.status in [Status.RUNNING, Status.PAUSED]:
                await server.stop()
            await server.start()
            return {
                "status": "success",
                "message": f"Server '{resolved_server_name}' restarted."
            }
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout while restarting server.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to restart server: {str(ex)}")

    # Shut down a server (DCS process) based on the provided name.
    # Endpoint:   /instance/shutdown
    # Method:     [POST]
    # Params:     - server_name   [required]
    #             - force         [optional, default: False]
    #             - maintenance   [optional, default: True]
    #             - when_empty    [optional, default: False]
    async def instance_shutdown(
        self,
        server_name: str = Query(...),
        force: bool = Query(False, description="Kill the DCS process instead of a graceful shutdown "
                                             "(a shutdown deferred by when_empty is always graceful)"),
        maintenance: bool = Query(True, description="Set the maintenance flag, so the Scheduler does not start the "
                                                    "server again"),
        when_empty: bool = Query(False, description="If players are connected, shut down once the server is empty")
    ):
        """Shut a server down, like /server shutdown."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status == Status.SHUTDOWN:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is already shut down.")

        # /server shutdown asks to force a shutdown in these states, we cannot
        if server.status in [Status.UNREGISTERED, Status.LOADING, Status.SHUTTING_DOWN] and not force:
            raise HTTPException(status_code=409,
                                detail=f"Server '{resolved_server_name}' is in {server.status.name} state, "
                                       f"use force to shut it down.")

        # force never cuts a session either: the deferred shutdown is a graceful one
        if when_empty and server.is_populated():
            # /server shutdown asks before replacing a pending action, we cannot
            if server.restart_pending or server.on_empty:
                raise HTTPException(status_code=409,
                                    detail=f"An action is already pending on server '{resolved_server_name}'.")
            # same as "later" in /server shutdown, run by the Scheduler on onServerEmpty
            server.on_empty = {
                "method": "shutdown",
                "maintenance": maintenance
            }
            server.restart_pending = True
            return {
                "status": "pending",
                "message": f"Server '{resolved_server_name}' will shut down when it is empty."
            }

        if maintenance:
            server.maintenance = True
        if server.on_empty:
            server.on_empty.clear()

        try:
            if force:
                await server.shutdown(force=True)
            else:
                # same as the Scheduler's teardown_dcs
                await self.bus.send_to_node({"command": "onShutdown", "server_name": server.name})
                await asyncio.sleep(1)
                await server.shutdown()
            if not maintenance and server.maintenance:
                server.maintenance = False
            await self.bot.audit("shut down DCS server through the RestAPI", server=server)
            return {
                "status": "success",
                "message": f"Server '{resolved_server_name}' shut down."
            }
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout while shutting down server.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to shut down server: {str(ex)}")

    # Restart a node, or all nodes, like /node restart.
    # Endpoint:   /node/restart
    # Method:     [POST]
    # Params:     - node_name     [optional, default: all nodes]
    #             - force         [optional, default: false]
    async def node_restart(
        self,
        background_tasks: BackgroundTasks,
        node_name: str | None = Query(None, description="Node to restart (default: all nodes)"),
        force: bool = Query(False, description="Restart even while a DCS update is running")
    ):
        """Restart a node, or all nodes, like /node restart. The response is sent before the restart.

        Every target goes through the ``restart_node`` ACTION, so this door answers exactly what the
        web console and ``/node restart`` answer: an in-flight DCS update refuses the restart, and a
        ``force`` call is the one way past it. The action itself audits one entry per node.

        This process restarts ITSELF last — as a background task, so the response is on the wire
        before ``is_shutdown`` is set. Its refusal therefore cannot come from the action: the node is
        asked the action's own question HERE, before the call is deferred, so a master that would be
        refused is answered with a refusal instead of a promise. A node that cannot answer is not
        busy, so an older node is never frozen out of its own restart.
        """
        if node_name and node_name not in self.node.all_nodes:
            raise HTTPException(status_code=404, detail=f"Node '{node_name}' not found.")

        ctx = ActionContext.from_plugin(self)
        restarted = []
        refusals = []
        try:
            for n in await self.node.get_active_nodes():
                if node_name and n != node_name:
                    continue
                result = await call_action("restart_node", ctx, node_name=n, force=force)
                if result.success:
                    restarted.append(n)
                else:
                    refusals.append(result.message)
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to restart node: {str(ex)}")

        self_target = not node_name or node_name == self.node.name
        if self_target:
            refusal = await self._self_restart_refusal(force)
            if refusal:
                refusals.append(refusal)
            else:
                background_tasks.add_task(call_action, "restart_node", ctx,
                                          node_name=self.node.name, force=force)
                restarted.append(self.node.name)
        if not restarted:
            if refusals:
                # Nothing restarted: the refusals ARE the answer, whichever node produced them.
                raise HTTPException(status_code=409, detail=" ".join(refusals))
            raise HTTPException(status_code=409, detail=f"Node '{node_name}' is not active.")
        message = f"Node(s) {', '.join(restarted)} restarting."
        if refusals:
            message = " ".join([message, *refusals])
        return {
            "status": "success",
            "message": message,
            "nodes": restarted
        }

    async def _self_restart_refusal(self, force: bool) -> str | None:
        """This process's own restart refusal, or None when it would be accepted.

        Asks the LOCAL node the same question the action's guard asks — no RPC, and no race with the
        shutdown the deferral exists to outrun. A node object that cannot answer (no accessor, or one
        that raises) is NOT busy, so an older node is never frozen out of its own restart.
        """
        accessor: Any = getattr(self.node, "dcs_update_in_progress", None)
        if not callable(accessor):
            return None
        try:
            answer: Any = accessor()
            updating = bool(await answer)
        except Exception as ex:
            self.log.warning(f"dcs_update_in_progress() failed for node '{self.node.name}': {ex}")
            return None
        if not updating or force:
            return None
        return DCS_UPDATE_REFUSAL.format(node=self.node.name, method="restart")


    # Return a listing of available missions
    # Endpoint:   /instance/missions
    # Method:     [GET]
    # Params:     - server_name   [required]
    async def instance_missions(self, server_name: str = Query(...)):
        """Return all missions for a given server."""
        # Resolve server
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        try:
            base_dir = await server.get_missions_dir()
            ignore = ['.dcssb']
            if server.locals.get('ignore_dirs'):
                ignore.extend(server.locals['ignore_dirs'])
            installed_missions = [os.path.expandvars(x) for x in await utils.get_cached_mission_list(server)]
            exp_base, file_list = await server.node.list_directory(
                base_dir, pattern=['*.miz', '*.sav'], traverse=True, ignore=ignore
            )
            missions = [
                {
                    "name": os.path.relpath(x, exp_base)[:-4],
                    "path": os.path.relpath(x, exp_base),
                    "installed": x in installed_missions or os.path.join(
                        os.path.dirname(x), '.dcssb', os.path.basename(x)
                    ) in installed_missions
                }
                for x in file_list
            ]
            return {
                "missions": missions,
                "count": len(missions)
            }
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to retrieve mission list: {str(ex)}")

    # Pause the mission on the provided server.
    # Endpoint:   /instance/mission/pause
    # Method:     [POST]
    # Params:     - server_name   [required]
    async def instance_mission_pause(self, server_name: str = Query(...)):
        """Pause the mission on the provided server."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status != Status.RUNNING:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not running.")

        try:
            await server.current_mission.pause()
            return {
                "status": "success",
                "message": f"Mission on server '{resolved_server_name}' paused."
            }
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to pause mission: {str(ex)}")

    # Unpause the mission on the provided server.
    # Endpoint:   /instance/mission/unpause
    # Method:     [POST]
    # Params:     - server_name   [required]
    async def instance_mission_unpause(self, server_name: str = Query(...)):
        """Unpause the mission on the provided server."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status != Status.PAUSED:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not paused.")

        try:
            await server.current_mission.unpause()
            return {
                "status": "success",
                "message": f"Mission on server '{resolved_server_name}' resumed."
            }
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to unpause mission: {str(ex)}")

    # Restart the mission on the provided server.
    # Endpoint:   /instance/mission/restart
    # Method:     [POST]
    # Params:     - server_name     [required]
    #             - run_extensions  [optional, default: False]
    #             - use_orig        [optional, default: True]
    #             - when_empty      [optional, default: False]
    async def instance_mission_restart(
        self,
        server_name: str = Query(...),
        run_extensions: bool = Query(False, description="Run the extensions (MizEdit, RealWeather, ...) on the mission"),
        use_orig: bool = Query(True, description="Start from the original mission (.orig)"),
        when_empty: bool = Query(False, description="If players are connected, restart once the server is empty")
    ):
        """Restart the mission on the provided server."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED, Status.STOPPED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is in {server.status.name} state.")

        if when_empty and server.is_populated():
            # /mission restart asks before replacing a pending action, we cannot
            if server.restart_pending or server.on_empty:
                raise HTTPException(status_code=409,
                                    detail=f"An action is already pending on server '{resolved_server_name}'.")
            # same as "later" in /mission restart, run by the Scheduler on onServerEmpty
            server.on_empty = {
                "method": "restart",
                "run_extensions": run_extensions,
                "use_orig": use_orig
            }
            server.restart_pending = True
            return {
                "status": "pending",
                "message": f"Mission on server '{resolved_server_name}' will restart when the server is empty."
            }

        try:
            if run_extensions and not server.locals.get('mission_rewrite', True) and server.status != Status.STOPPED:
                await server.stop()
            await server.restart(modify_mission=run_extensions, use_orig=use_orig)
            return {
                "status": "success",
                "message": f"Mission on server '{resolved_server_name}' restarted."
            }
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout while restarting mission.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to restart mission: {str(ex)}")

    # Load the provided mission on the provided server.
    # Endpoint:   /instance/mission/load
    # Method:     [POST]
    # Params:     - server_name   [required]
    #            - mission_name  [required]
    async def instance_mission_load(self, server_name: str = Query(...), mission_name: str = Query(...)):
        """Load a mission on the provided server."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED, Status.STOPPED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is in {server.status.name} state.")

        try:
            mission_path = os.path.join(await server.get_missions_dir(), mission_name)
            missions = await server.getMissionList()
            
            # Try to find the mission in the mission list
            mission_idx = None
            for idx, mission in enumerate(missions):
                if mission.endswith(mission_name) or os.path.normpath(mission) == os.path.normpath(mission_path):
                    mission_idx = idx
                    break
            
            if mission_idx is None:
                raise HTTPException(status_code=404, detail=f"Mission '{mission_name}' not found in mission list.")
            
            await server.loadMission(missions[mission_idx], modify_mission=False)
            return {
                "status": "success",
                "message": f"Mission '{mission_name}' loaded on server '{resolved_server_name}'."
            }
        except HTTPException:
            raise
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout while loading mission.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to load mission: {str(ex)}")
    
    # Upload a mission file to the provided server.
    # Endpoint:   /instance/mission/load
    # Method:     [POST]
    # Params:     - server_name   [required]
    async def mission_upload(self,
        server_name: str = Query(..., description="Name of the server to upload the mission to"),
        file: UploadFile = File(..., description="Mission file (.miz)"),
        filename: str = Form(..., description="Filename for the mission file (required)"),
        load_after: bool = Form(..., description="Load mission after upload (default: False)")
    ) -> MissionUploadResponse:
        """Upload a .miz mission file to the specified server. Optionally load after upload.

        The WRITE goes through the ``upload_mission`` ACTION — the ONE implementation the console
        will share — so this endpoint stops having its own: the posted name is validated IN the
        action (a traversal or a non-``.miz`` name is refused before anything is written) and every
        byte goes through the bot's own ``Server.uploadMission``. ``force=True`` preserves this
        endpoint's long-standing behaviour of replacing an existing mission.
        """
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")
        if server.status not in [Status.RUNNING, Status.PAUSED, Status.STOPPED] \
                and server.status not in (Status.LOADING, Status.SHUTTING_DOWN):
            # A BUSY state is NOT answered here: the action's own refusal carries the sentence every
            # surface uses, and the mapping below hands it to the caller verbatim.
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is in {server.status.name} state.")
        use_filename = filename or (file.filename or "")
        contents = await file.read()
        result = await call_action("upload_mission", ActionContext.from_plugin(self),
                                   server_name=resolved_server_name, name=use_filename,
                                   source=contents, force=True)
        if not result.success:
            # The action's typed refusal (a traversal / non-.miz name, a write error, a mission in
            # use) is the client's answer — never a 500 for a bad request.
            raise HTTPException(status_code=400, detail=result.message)
        msg = result.message
        if load_after:
            base_dir = await server.get_missions_dir()
            # Load what was ACTUALLY written: the action's validated ``filename`` (it always sets one
            # on success), never the raw form leaf — if sanitisation altered the name, the raw leaf
            # would name a file that is not there and ``loadMission`` would target nothing.
            written = getattr(result, "filename", "") or use_filename
            await server.loadMission(os.path.join(base_dir, written), modify_mission=False)
            msg += " Mission loaded."
        return MissionUploadResponse.model_validate({
            "status": "success",
            "message": msg
        })

    ## convertCoordinates Function
    ## ----------------------------------------------
    ## string: convertable
    ## enum: mgrs | latlon | meters
    ## ----------------------------------------------
    async def convertCoordinates(self, server_name: str = Query(...), coordinates: str = Query(...)):
        """Return all meters for a given lat/lon on a server."""
        # Resolve server
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        # Remove leading/trailing whitespace
        coordinates = coordinates.strip()
        ddm_input = None

        # Lat/Lon (decimal degrees)
        if re.match(r'^-?\d{1,3}\.\d{3,},\s*-?\d{1,3}\.\d{3,}$', coordinates):
            lat_str, lon_str = [x.strip() for x in coordinates.split(",")]
            latitude = float(lat_str)
            longitude = float(lon_str)
            convertLatLonToMeters = {
                "command": "convertLatLonToMeters",
                "lat": latitude,
                "lon": longitude
            }
            meters = await server.send_to_dcs_sync(convertLatLonToMeters, timeout=60)
            x = meters['x']
            y = meters['y']

        # DMS (N53°37'38" E10°00'10")
        elif re.match(r'^([NS])(\d{1,3})°(\d{1,2})\'(\d{1,2})"\s*([EW])(\d{1,3})°(\d{1,2})\'(\d{1,2})"$', coordinates):
            dms_match = re.match(r'^([NS])(\d{1,3})°(\d{1,2})\'(\d{1,2})"\s*([EW])(\d{1,3})°(\d{1,2})\'(\d{1,2})"$', coordinates)
            lat_hem, lat_deg, lat_min, lat_sec, lon_hem, lon_deg, lon_min, lon_sec = dms_match.groups()
            latitude = int(lat_deg) + int(lat_min)/60 + float(lat_sec)/3600
            if lat_hem == 'S':
                latitude = -latitude
            longitude = int(lon_deg) + int(lon_min)/60 + float(lon_sec)/3600
            if lon_hem == 'W':
                longitude = -longitude
            convertLatLonToMeters = {
                "command": "convertLatLonToMeters",
                "lat": latitude,
                "lon": longitude
            }
            meters = await server.send_to_dcs_sync(convertLatLonToMeters, timeout=60)
            x = meters['x']
            y = meters['y']

        # DDM (N53°37.633 E010°0.173)
        elif re.match(r'^([NS])(\d{1,3})°(\d{1,2}\.\d{1,5})\s*([EW])(\d{1,3})°(\d{1,2}\.\d{1,5})$', coordinates):
            ddm_match = re.match(r'^([NS])(\d{1,3})°(\d{1,2}\.\d{1,5})\s*([EW])(\d{1,3})°(\d{1,2}\.\d{1,5})$', coordinates)
            lat_hem, lat_deg, lat_min, lon_hem, lon_deg, lon_min = ddm_match.groups()
            latitude = int(lat_deg) + float(lat_min)/60
            if lat_hem == 'S':
                latitude = -latitude
            longitude = int(lon_deg) + float(lon_min)/60
            if lon_hem == 'W':
                longitude = -longitude
            convertLatLonToMeters = {
                "command": "convertLatLonToMeters",
                "lat": latitude,
                "lon": longitude
            }
            meters = await server.send_to_dcs_sync(convertLatLonToMeters, timeout=60)
            x = meters['x']
            y = meters['y']
            ddm_input = coordinates

        # MGRS (with or without spaces)
        elif re.match(r'^\d{1,2}[C-HJ-NP-X][A-Z]{2}\s?\d{1,5}\s?\d{1,5}$', coordinates.replace(' ', '')):
            mgrs_clean = coordinates.replace(' ', '')
            try:
                latitude, longitude = utils.mgrs_to_dd(mgrs_clean)
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Invalid MGRS coordinate: {coordinates}. Error: {str(e)}")
            convertLatLonToMeters = {
                "command": "convertLatLonToMeters",
                "lat": latitude,
                "lon": longitude
            }
            meters = await server.send_to_dcs_sync(convertLatLonToMeters, timeout=60)
            x = meters['x']
            y = meters['y']

        # Meters (x, y)
        elif re.match(r'^-?\d+,\s*-?\d+$', coordinates):
            x_str, y_str = [x.strip() for x in coordinates.split(",")]
            x = int(x_str)
            y = int(y_str)
            convertMetersToLatLon = {
                "command": "convertMetersToLatLon",
                "x": x,
                "y": y
            }
            latlon = await server.send_to_dcs_sync(convertMetersToLatLon, timeout=60)
            latitude = latlon["lat"]
            longitude = latlon["lon"]
            meters = {"x": x, "y": y}

        else:
            raise HTTPException(status_code=400, detail=f"Coordinate string is not valid")

        # Now, generate all output formats from latitude/longitude
        d, m, s, f = utils.dd_to_dms(latitude)
        lat_dms = f"{'N' if d > 0 else 'S'} {int(abs(d)):02d}°{int(abs(m)):02d}'{int(abs(s)):02d}.{int(abs(f)):02d}\""
        d, m, s, f = utils.dd_to_dms(longitude)
        lon_dms = f"{'E' if d > 0 else 'W'} {int(abs(d)):03d}°{int(abs(m)):02d}'{int(abs(s)):02d}.{int(abs(f)):02d}\""

        mgrs_raw = utils.dd_to_mgrs(latitude, longitude)
        def format_mgrs(mgrs):
            if len(mgrs) < 10:
                return mgrs
            zone = mgrs[:2]
            band = mgrs[2]
            sq = mgrs[3:5]
            easting = mgrs[5:10]
            northing = mgrs[10:]
            return f"{zone}{band} {sq} {easting} {northing}"
        mgrs = format_mgrs(mgrs_raw)

        # Round lat/lon to 5 decimals
        latlon_str = f"{round(latitude, 5)}, {round(longitude, 5)}"

        # DDM rounding: round minutes to 5 decimals
        def dd_to_dmm_5(lat, lon):
            def dmm(val, hemi_pos, hemi_neg):
                hemi = hemi_pos if val >= 0 else hemi_neg
                deg = int(abs(val))
                min_ = round((abs(val) - deg) * 60, 5)
                return f"{hemi}{deg:02d}°{min_:0.5f}"
            return f"{dmm(lat, 'N', 'S')} {dmm(lon, 'E', 'W')}"

        ddm_val = ddm_input if ddm_input else dd_to_dmm_5(latitude, longitude)

        rtnArray = {
            "latlon": latlon_str,
            "mgrs": mgrs,
            "dms": f"{lat_dms} {lon_dms}",
            "ddm": ddm_val,
            "meters": {
                "x": x,
                "y": y
                },
        }
        return rtnArray

    # Get waypoints for a named group in the current mission.
    # Endpoint:   /mission/group/waypoints
    # Method:     [GET]
    # Params:     - server_name   [required]
    #             - group_name    [required]
    #             - group_type    [required]  plane | helicopter | vehicle | ship | static
    async def group_waypoints(
        self,
        server_name: str = Query(..., description="Name of the server"),
        group_name: str = Query(..., description="Name of the group to retrieve waypoints for"),
        group_type: Literal["plane", "helicopter", "vehicle", "ship", "static"] = Query(..., description="Category of the group")
    ) -> GroupWaypointsResponse:
        """Return the lat/lon waypoints for a named group in the current mission."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not running or paused.")

        try:
            result = await server.send_to_dcs_sync(
                {"command": "getGroupWaypoints", "name": group_name, "group_type": group_type},
                timeout=60
            )
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout waiting for DCS response.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to retrieve waypoints: {str(ex)}")

        if result.get("error"):
            raise HTTPException(status_code=404, detail=result["error"])

        raw_waypoints = result.get("waypoints", {})
        sorted_waypoints = dict(
            sorted(raw_waypoints.items(), key=lambda item: int(item[0][2:]))
        )

        return GroupWaypointsResponse(
            group_name=group_name,
            group_type=group_type,
            waypoints=sorted_waypoints
        )

    # Get details for a single group in the current mission.
    # Endpoint:   /mission/group
    # Method:     [GET]
    # Params:     - server_name   [required]
    #             - coalition     [required]  blue | red | neutral
    #             - group_name    [required]
    #             - group_type    [optional]  plane | helicopter | vehicle | ship | static
    async def mission_group(
        self,
        server_name: str = Query(..., description="Name of the server"),
        coalition: str = Query(..., description="Coalition ('blue', 'red', 'neutral')"),
        group_name: str = Query(..., description="Name of the group to retrieve details for"),
        group_type: str | None = Query(default=None, description="Optional category of the group ('plane', 'helicopter', 'vehicle', 'ship', 'static')")
    ) -> MissionGroupResponse:
        """Return details for a single group in the current mission."""
        if group_type and group_type.lower() not in ["plane", "helicopter", "vehicle", "ship", "static"]:
            raise HTTPException(status_code=400, detail=f"Invalid group_type '{group_type}'. Must be 'plane', 'helicopter', 'vehicle', 'ship', or 'static'.")

        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not running or paused.")

        payload = {
            "command": "getMissionGroup",
            "group_name": group_name,
            "coalition": coalition
        }
        if group_type:
            payload["group_type"] = group_type

        try:
            result = await server.send_to_dcs_sync(payload, timeout=60)
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout waiting for DCS response.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to retrieve mission group: {str(ex)}")

        if result.get("error"):
            raise HTTPException(status_code=404, detail=result["error"])

        group_data = result.get("group", {})
        return MissionGroupResponse.model_validate(group_data)

    # Get all groups in the currently running mission for a coalition.
    # Endpoint:   /mission/groups
    # Method:     [GET]
    # Params:     - server_name   [required]
    #             - coalition     [required]  blue | red | neutral
    #             - group_type    [optional]  plane | helicopter | vehicle | ship | static
    async def mission_groups(
        self,
        server_name: str = Query(..., description="Name of the server"),
        coalition: str = Query(..., description="Coalition ('blue', 'red', 'neutral')"),
        group_type: str | None = Query(default=None, description="Optional category to filter groups by ('plane', 'helicopter', 'vehicle', 'ship', 'static')")
    ) -> MissionGroupsResponse:
        """Return all groups in the currently running mission for a coalition."""
        if group_type and group_type.lower() not in ["plane", "helicopter", "vehicle", "ship", "static"]:
            raise HTTPException(status_code=400, detail=f"Invalid group_type '{group_type}'. Must be 'plane', 'helicopter', 'vehicle', 'ship', or 'static'.")

        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not running or paused.")

        payload = {
            "command": "getMissionGroups",
            "coalition": coalition
        }
        if group_type:
            payload["group_type"] = group_type

        try:
            result = await server.send_to_dcs_sync(payload, timeout=60)
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout waiting for DCS response.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to retrieve mission groups: {str(ex)}")

        if result.get("error"):
            raise HTTPException(status_code=404, detail=result["error"])

        return MissionGroupsResponse.model_validate(result)

    # Get bullseye coordinates for blue and red coalitions in the current mission.
    # Endpoint:   /mission/bullseyes
    # Method:     [GET]
    # Params:     - server_name   [required]
    async def mission_bullseyes(
        self,
        server_name: str = Query(..., description="Name of the server")
    ) -> MissionBullseyesResponse:
        """Return mission bullseye coordinates for blue and red coalitions."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not running or paused.")

        try:
            result = await server.send_to_dcs_sync(
                {"command": "getMissionBullseyes"},
                timeout=60
            )
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout waiting for DCS response.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to retrieve mission bullseyes: {str(ex)}")

        if result.get("error"):
            raise HTTPException(status_code=404, detail=result["error"])

        return MissionBullseyesResponse(
            bullseyes=result.get("bullseyes", [])
        )

    # Get mission drawing objects grouped by layer.
    # Endpoint:   /mission/drawings
    # Method:     [GET]
    # Params:     - server_name   [required]
    async def mission_drawings(
        self,
        server_name: str = Query(..., description="Name of the server")
    ) -> MissionDrawingsResponse:
        """Return mission drawings grouped by layer name."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not running or paused.")

        try:
            result = await server.send_to_dcs_sync(
                {"command": "getMissionDrawings"},
                timeout=60
            )
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout waiting for DCS response.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to retrieve mission drawings: {str(ex)}")

        if result.get("error"):
            raise HTTPException(status_code=404, detail=result["error"])

        raw_drawings = result.get("drawings", {})
        normalized_drawings: dict[str, list[dict[str, Any]]] = {}

        def _is_lua_null_placeholder(value: Any) -> bool:
            return isinstance(value, dict) and len(value) == 0

        def _convert_lua_nulls(value: Any) -> Any:
            if _is_lua_null_placeholder(value):
                return None
            if isinstance(value, list):
                return [_convert_lua_nulls(item) for item in value]
            if isinstance(value, dict):
                return {k: _convert_lua_nulls(v) for k, v in value.items()}
            return value

        if isinstance(raw_drawings, dict):
            for layer_name, layer_data in raw_drawings.items():
                if isinstance(layer_data, list):
                    normalized_drawings[layer_name] = cast(list[dict[str, Any]], _convert_lua_nulls(layer_data))
                elif _is_lua_null_placeholder(layer_data):
                    normalized_drawings[layer_name] = []

        return MissionDrawingsResponse(
            drawings=normalized_drawings
        )

    # Get current and mission-related data for a named unit.
    # Endpoint:   /mission/unit
    # Method:     [GET]
    # Params:     - server_name   [required]
    #             - unit_name     [required]
    async def mission_unit(
        self,
        server_name: str = Query(..., description="Name of the server"),
        unit_name: str = Query(..., description="Name of the unit to retrieve")
    ) -> MissionUnitResponse:
        """Return current mission unit information for a named unit."""
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in [Status.RUNNING, Status.PAUSED]:
            raise HTTPException(status_code=409, detail=f"Server '{resolved_server_name}' is not running or paused.")

        try:
            result = await server.send_to_dcs_sync(
                {"command": "getMissionUnit", "name": unit_name},
                timeout=60
            )
        except (TimeoutError, asyncio.TimeoutError):
            raise HTTPException(status_code=504, detail="Timeout waiting for DCS response.")
        except Exception as ex:
            self.log.exception(ex)
            raise HTTPException(status_code=500, detail=f"Failed to retrieve mission unit data: {str(ex)}")

        if result.get("error"):
            raise HTTPException(status_code=404, detail=result["error"])

        return MissionUnitResponse.model_validate(result)

    async def airbases(self, server_name: str = Query(...)):
        """Return all airbases for a given server."""
        # Resolve server
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        # Return all airbases
        return {
            "airbases": server.current_mission.airbases if server.current_mission else []
        }

    async def airbase_info(self, server_name: str = Query(...), airbase_name: str = Query(...)):
        """Return all information for a given airbase on a server."""
        # Resolve server
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        # Get airbase info using the same logic as mission/commands.py get_airbase
        airbase_data = await server.send_to_dcs_sync({"command": "getAirbase", "name": airbase_name}, timeout=60)

        airbase = next((x for x in server.current_mission.airbases if x['name'] == airbase_name), None)
        if airbase:
            # Safely assign 'mgrs', generate if missing
            mgrs_val = airbase.get('mgrs')
            if not mgrs_val:
                try:
                    mgrs_val = utils.dd_to_mgrs(airbase_data['lat'], airbase_data['lon'])
                except Exception:
                    mgrs_val = None
                    
            airbase_data['mgrs'] = mgrs_val
            airbase_data['magVar'] = airbase.get('magVar')

        # Return all information on the airbase
        return {
            "airbase": airbase_data,
        }
    
    async def airbase_atis(self, server_name: str = Query(...), airbase_name: str = Query(...)) -> AirbaseAtisResponse:
        """Return ATIS information for a given airbase on a server."""
        # Resolve server
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if server.status not in[Status.RUNNING, Status.PAUSED]:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not running.")

        # read the cache first ...
        airbase_data = next((
            x for x in server.current_mission.airbases
            if airbase_name == x['name']
        ), None) if server.current_mission else None

        # ... then read the airbase information from the running mission
        if not airbase_data:
            airbase_data = await server.send_to_dcs_sync({
                "command": "getAirbase",
                "name": airbase_name
            })

        atisData = await server.send_to_dcs_sync({
            "command": "getWeatherInfo",
            "x": airbase_data['position']['x'],
            "y": airbase_data['position']['y'],
            "z": airbase_data['position']['z']
        }, timeout=60)

        runway_list = airbase_data.get('runwayList') or []
        wind_data = atisData.get('wind', {})
        wind_dir = (wind_data.get('dir', 0) + 180) % 360

        # Return only the ATIS info
        ret = {
            "temp": atisData['temp'],
            "qfe": atisData['qfe'],
            "qnh": atisData['qnh'],
            "turbulence": int(atisData.get('turbulence', 0) * const.METER_PER_SECOND_IN_KNOTS + 0.5),
            "wind": {
                "speed": int(wind_data.get('speed', 0) * const.METER_PER_SECOND_IN_KNOTS + 0.5),
                "dir": wind_dir,
            },
            "active_runways": utils.get_active_runways(runway_list, wind_data) if runway_list else ['n/a']
        }
        if atisData.get('clouds', {}).get('preset'):
            ret['preset'] = atisData['clouds']['preset']

        ret['clouds'] = {
            "base": int(atisData.get('clouds', {}).get('base', 0) * const.METER_IN_FEET + 0.5),
            "thickenss": int(atisData.get('clouds', {}).get('thickness', 0) * const.METER_IN_FEET + 0.5),
            "density": atisData.get('clouds', {}).get('density', 0)
        }

        visibility: int = atisData.get('weather', {}).get('visibility', {}).get('distance', 80000)
        fog = await server.send_to_dcs_sync({
            "command": "getFog"
        })
        if fog['thickness'] > 0:
            visibility = int(fog['visibility'])

        ret['visibility'] = int(visibility / const.METER_IN_FEET)

        return AirbaseAtisResponse.model_validate(ret)

    async def airbase_warehouse(self, server_name: str = Query(...), airbase_name: str = Query(...)):
        """Return warehouse information for a given airbase on a server."""
        # Resolve server
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        # Get airbase info using the same logic as mission/commands.py get_airbase
        airbase_data = await server.send_to_dcs_sync({"command": "getAirbase", "name": airbase_name}, timeout=60)
        if not airbase_data or 'warehouse' not in airbase_data:
            raise HTTPException(status_code=404, detail=f"Airbase '{airbase_name}' not found or has no warehouse data.")

        # Return only the warehouse info (and unlimited flags for completeness)
        return {
            "warehouse": airbase_data.get("warehouse", {}),
            "unlimited": airbase_data.get("unlimited", {}),
        }
    
    async def set_warehouse_item(self, server_name: str = Form(...), airbase_name: str = Form(...), item: str = Form(...), value: int = Form(...)) -> AirbaseSetWarehouseItemResponse:
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")
        await server.send_to_dcs_sync({
            "command": "setWarehouseItem",
            "name": airbase_name,
            "item": item,
            "value": value
        }, timeout=60)
        
        return AirbaseSetWarehouseItemResponse(
            item=item,
            server_name=server_name,
            value=value
        )
    
    async def capture_airbase(self, server_name: str = Form(...), airbase_name: str = Form(...), coalition: int = Form(...))-> AirbaseCaptureResponse:
        resolved_server_name, server = self.get_resolved_server(server_name)
        if not server:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")

        if not server.current_mission:
            raise HTTPException(status_code=404, detail=f"Server '{server_name}' not running.")

        airbase = next((x for x in server.current_mission.airbases if x['name'] == airbase_name), None)
        if not airbase:
            raise HTTPException(status_code=404, detail=f"Airbase '{airbase_name}' not found.")

        await server.send_to_dcs_sync({
            "command": "captureAirbase",
            "name": airbase_name,
            "coalition": coalition
        }, timeout=60)

        # change the coalition
        airbase['coalition'] = coalition

        return AirbaseCaptureResponse(
            server_name=server_name,
            airbase_name=airbase_name,
            coalition=coalition
        )

    @async_cache
    async def get_ucid(self, nick: str, date: str | datetime | None = None) -> str:
        if date and isinstance(date, str):
            try:
                date = datetime.fromisoformat(date)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid date format")
            player_seen = "AND DATE_TRUNC('second', last_seen) = DATE_TRUNC('second', %(date)s)"
            hist_seen = "AND DATE_TRUNC('second', time) = DATE_TRUNC('second', %(date)s)"
        else:
            player_seen = ""
            hist_seen = ""
        # players holds the current name only; players_hist holds each former name, in force until its
        # time. Both carriers are candidates: newest first, players wins a tie.
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(f"""
                    SELECT ucid
                    FROM (
                        SELECT ucid, last_seen AS seen, 0 AS origin
                        FROM players
                        WHERE name = %(nick)s
                        {player_seen}
                        UNION ALL
                        SELECT ucid, time AS seen, 1 AS origin
                        FROM players_hist
                        WHERE name = %(nick)s
                        {hist_seen}
                    ) AS candidates
                    ORDER BY seen DESC NULLS LAST, origin
                    LIMIT 1
                """, {"nick": nick, "date": date})
                row = await cursor.fetchone()
                if not row:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Player {nick} not found"
                    )
                return row['ucid']

    async def serverstats(self, server_name: str = Query(default=None)):
        self.log.debug(f'Calling /serverstats with server_name = {server_name}')
        
        # Resolve server name and get server object
        resolved_server_name, server = self.get_resolved_server(server_name)
        
        serverstats = {}
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                # For mv_serverstats, we can directly filter by server_name
                if resolved_server_name:
                    where_clause = "WHERE server_name = %(server_name)s"
                    params = {"server_name": resolved_server_name}
                else:
                    where_clause = ""
                    params = {}
                    
                await cursor.execute(f"""
                    SELECT COALESCE(SUM("totalPlayers"), 0) AS "totalPlayers", 
                           COALESCE(SUM("totalPlaytime"), 0) AS "totalPlaytime",
                           COALESCE(SUM("avgPlaytime"), 0) AS "avgPlaytime",
                           COALESCE(SUM("totalSorties"), 0) AS "totalSorties",
                           COALESCE(SUM("totalSorties"), 0) AS "totalSessions", 
                           COALESCE(SUM("totalKills"), 0) AS "totalKills",
                           COALESCE(SUM("totalDeaths"), 0) AS "totalDeaths", 
                           COALESCE(SUM("totalPvPKills"), 0) AS "totalPvPKills",
                           COALESCE(SUM("totalPvPDeaths"), 0) AS "totalPvPDeaths" 
                    FROM mv_serverstats
                    {where_clause}
                """, params)
                serverstats = await cursor.fetchone()

                # Get active players count
                if server:
                    serverstats['activePlayers'] = len(server.get_active_players())
                elif resolved_server_name:
                    serverstats['activePlayers'] = 0  # Server not found but name was provided
                else:
                    # Global stats - sum all servers
                    active = sum(len(s.get_active_players()) for s in self.bot.servers.values())
                    serverstats['activePlayers'] = active

                # Get daily players trend
                if resolved_server_name:
                    join_sql = "JOIN missions m ON s.mission_id = m.id"
                    where_sql = "WHERE s.hop_on > (now() AT TIME ZONE 'utc') - interval '7 days' AND m.server_name = %(server_name)s"
                else:
                    join_sql = ""
                    where_sql = "WHERE s.hop_on > (now() AT TIME ZONE 'utc') - interval '7 days'"
                    
                await cursor.execute(f"""
                    WITH date_series AS (
                        SELECT generate_series(
                            DATE_TRUNC('day', (now() AT TIME ZONE 'utc') - interval '7 days'),
                            DATE_TRUNC('day', now() AT TIME ZONE 'utc'),
                            interval '1 day'
                        ) AS date
                    ),
                    player_counts AS (
                        SELECT DATE_TRUNC('day', s.hop_on) AS date, COUNT(DISTINCT player_ucid) as player_count
                        FROM statistics s 
                        {join_sql}
                        {where_sql}
                        GROUP BY 1
                    )
                    SELECT ds.date, COALESCE(pc.player_count, 0) as player_count
                    FROM date_series ds
                    LEFT JOIN player_counts pc ON ds.date = pc.date
                    ORDER BY ds.date
                """, {"server_name": resolved_server_name})
                serverstats['daily_players'] = await cursor.fetchall()
        return ServerStats.model_validate(serverstats)

    async def server_attendance(self, server_name: str = Query(default=None)):
        """Get detailed server attendance statistics using monitoring infrastructure patterns"""
        self.log.debug(f'Calling /server_attendance with server_name = {server_name}')
        
        # Resolve server name alias to actual name
        resolved_server_name = self.resolve_server_name(server_name)
        
        # Get current players count
        current_players = 0
        if resolved_server_name:
            server = self.bot.servers.get(resolved_server_name)
            current_players = len(server.get_active_players()) if server else 0
            where_clause = "AND m.server_name = %(server_name)s"
            params = {"server_name": resolved_server_name}
        else:
            for server in self.bot.servers.values():
                current_players += len(server.get_active_players())
            where_clause = ""
            params = {}

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                # Get basic statistics for different periods using monitoring plugin pattern
                periods = {
                    '24h': "s.hop_on > (now() AT TIME ZONE 'utc') - interval '24 hours'",
                    '7d': "s.hop_on > (now() AT TIME ZONE 'utc') - interval '7 days'",
                    '30d': "s.hop_on > (now() AT TIME ZONE 'utc') - interval '30 days'"
                }
                
                stats: dict[str, Any] = {"current_players": current_players}
                
                for period_key, time_filter in periods.items():
                    # Use same SQL structure as ServerUsage in monitoring plugin
                    sql = f"""
                        SELECT 
                            COUNT(DISTINCT s.player_ucid) AS unique_players,
                            COALESCE(ROUND(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))) / 3600), 0) AS total_playtime_hours,
                            COUNT(DISTINCT p.discord_id) AS discord_members
                        FROM statistics s
                        JOIN missions m ON m.id = s.mission_id 
                        LEFT JOIN players p ON s.player_ucid = p.ucid
                        WHERE s.hop_off IS NOT NULL
                        AND {time_filter}
                        {where_clause}
                    """
                    await cursor.execute(sql, params)
                    row = await cursor.fetchone()
                    
                    if row:
                        stats[f"unique_players_{period_key}"] = int(row['unique_players'] or 0)
                        stats[f"total_playtime_hours_{period_key}"] = float(row['total_playtime_hours'] or 0.0)
                        stats[f"discord_members_{period_key}"] = int(row['discord_members'] or 0)

                # Get daily trend for last 7 days (simpler version)
                await cursor.execute(f"""
                    WITH date_series AS (
                        SELECT generate_series(
                            DATE_TRUNC('day', (now() AT TIME ZONE 'utc') - interval '7 days'),
                            DATE_TRUNC('day', now() AT TIME ZONE 'utc'),
                            interval '1 day'
                        ) AS date
                    ),
                    daily_counts AS (
                        SELECT 
                            DATE_TRUNC('day', s.hop_on) as date,
                            COUNT(DISTINCT s.player_ucid) as unique_players
                        FROM statistics s 
                        JOIN missions m ON m.id = s.mission_id
                        WHERE s.hop_on > (now() AT TIME ZONE 'utc') - interval '7 days'
                        {where_clause}
                        GROUP BY 1
                    )
                    SELECT ds.date, COALESCE(dc.unique_players, 0) as unique_players
                    FROM date_series ds
                    LEFT JOIN daily_counts dc ON ds.date = dc.date
                    ORDER BY ds.date
                """, params)
                
                daily_data = await cursor.fetchall()
                stats["daily_trend"] = [
                    {
                        "date": row['date'].strftime("%Y-%m-%d"),
                        "unique_players": int(row['unique_players'])
                    }
                    for row in daily_data
                ]

                # Add top theatres (from TopTheatresPerServer)
                await cursor.execute(f"""
                    SELECT m.mission_theatre, 
                           COALESCE(ROUND(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))) / 3600), 0) AS playtime_hours 
                    FROM missions m, statistics s
                    WHERE m.id = s.mission_id
                    AND s.hop_off IS NOT NULL
                    {where_clause}
                    GROUP BY 1
                    ORDER BY 2 DESC
                    LIMIT 5
                """, params)
                theatres_data = await cursor.fetchall()
                stats["top_theatres"] = [
                    {
                        "theatre": row['mission_theatre'],
                        "playtime_hours": int(row['playtime_hours'])
                    }
                    for row in theatres_data
                ]

                # Add top missions (from TopMissionPerServer)  
                await cursor.execute(f"""
                    SELECT trim(regexp_replace(m.mission_name, %(mission_filter)s, ' ', 'g')) AS mission_name, 
                           ROUND(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))) / 3600) AS playtime_hours 
                    FROM missions m, statistics s 
                    WHERE m.id = s.mission_id 
                    AND s.hop_off IS NOT NULL
                    {where_clause}
                    GROUP BY 1
                    ORDER BY 2 DESC
                    LIMIT 3
                """, {**params, "mission_filter": self.bot.filter['mission_name']})
                missions_data = await cursor.fetchall()
                stats["top_missions"] = [
                    {
                        "mission_name": row['mission_name'],
                        "playtime_hours": int(row['playtime_hours'])
                    }
                    for row in missions_data
                ]

                # Add top modules (from TopModulesPerServer)
                await cursor.execute(f"""
                    SELECT s.slot, COUNT(s.slot) AS total_uses, 
                           COALESCE(ROUND(SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on))) / 3600),0) AS playtime_hours, 
                           COUNT(DISTINCT s.player_ucid) AS unique_players 
                    FROM missions m, statistics s 
                    WHERE m.id = s.mission_id
                    AND s.hop_off IS NOT NULL
                    {where_clause}
                    GROUP BY s.slot 
                    ORDER BY 3 DESC 
                    LIMIT 10
                """, params)
                modules_data = await cursor.fetchall()
                stats["top_modules"] = [
                    {
                        "module": row['slot'],
                        "playtime_hours": int(row['playtime_hours']),
                        "unique_players": int(row['unique_players']),
                        "total_uses": int(row['total_uses'])
                    }
                    for row in modules_data
                ]

                await cursor.execute(f"""
                    SELECT SUM("totalSorties") AS total_sorties,
                           SUM("totalSorties") AS total_sessions,
                           SUM("totalKills") AS total_kills,
                           SUM("totalDeaths") AS total_deaths,
                           SUM("totalPvPKills") AS total_pvp_kills,
                           SUM("totalPvPDeaths") AS total_pvp_deaths
                    FROM mv_serverstats m
                    WHERE 1 = 1
                    {where_clause}
                """, params)
                mv_row = await cursor.fetchone()
                
                if mv_row:
                    stats["total_sorties"] = int(mv_row['total_sorties'] or 0)
                    stats["total_sessions"] = int(mv_row['total_sessions'] or 0)
                    stats["total_kills"] = int(mv_row['total_kills'] or 0)
                    stats["total_deaths"] = int(mv_row['total_deaths'] or 0)
                    stats["total_pvp_kills"] = int(mv_row['total_pvp_kills'] or 0)
                    stats["total_pvp_deaths"] = int(mv_row['total_pvp_deaths'] or 0)

        return ServerAttendanceStats.model_validate(stats)

    def resolve_server_name(self, server_name: str | None) -> str | None:
        """Resolve server alias (instance name) to actual DCS server name"""
        if not server_name:
            return None
        
        # Check if it's already a full DCS server name
        if server_name in self.bot.servers:
            return server_name
            
        # Check if it's an instance name (alias) - find by instance name
        for instance_name, instance in self.bus.node.instances.items():
            if instance_name == server_name and instance.server:
                return instance.server.name  # return the full DCS name
        
        # Return original if not found
        return server_name

    def get_resolved_server(self, server_name: str | None) -> tuple[str | None, Server | None]:
        """
        Resolve server name and get server object.
        Returns (resolved_name, server_object)
        """
        resolved_name = self.resolve_server_name(server_name)
        server = self.bot.servers.get(resolved_name) if resolved_name else None
        return resolved_name, server

    async def get_weather_info(self, server: Server) -> WeatherInfo | None:
        """Get current weather information from DCS server"""
        if server.status not in [Status.RUNNING, Status.PAUSED]:
            return None
            
        # Check if we have weather data from the current mission
        if not server.current_mission:
            return None
            
        if not hasattr(server.current_mission, 'weather'):
            return None
            
        if not server.current_mission.weather:
            return None
            
        try:
            weather_data = server.current_mission.weather
            
            # Extract wind data (use ground level wind by default)
            wind_data = weather_data.get('wind', {}).get('atGround', {})
            wind_dir = (int(wind_data.get('dir', 0)) + 180) % 360

            # Extract clouds data (it's directly in weather_data, not separate)
            clouds_data = weather_data.get('clouds', {})

            visibility = weather_data.get('visibility', {}).get('distance', 10000)
            if weather_data.get('enable_fog', False):
                fog_vis = weather_data.get('fog', {}).get('visibility', 10000)
                if fog_vis < visibility:
                    visibility = fog_vis
            if weather_data.get('enabled_dust', False):
                dust_vis = weather_data.get('dust_density', {}).get('enable_dust', 10000)
                if dust_vis < visibility:
                    visibility = dust_vis
            if visibility >= 10000:
                visibility = 10000

            # Map DCS weather data to our model using actual structure
            return WeatherInfo(
                temperature=weather_data.get('season', {}).get('temperature'),
                wind_speed=int(wind_data.get('speed', 0) * const.METER_PER_SECOND_IN_KNOTS + 0.5),
                wind_direction=wind_dir,
                turbulence=int(weather_data.get('turbulence', 0)  * const.METER_PER_SECOND_IN_KNOTS + 0.5),
                pressure=weather_data.get('qnh'),  # QNH pressure in mmHg
                clouds_base=int(clouds_data.get('base', 0) * const.METER_IN_FEET + 0.5),
                clouds_density=clouds_data.get('density', 0),
                clouds_thickness=int(clouds_data.get('thickness', 0) * const.METER_IN_FEET + 0.5),
                precipitation=clouds_data.get('iprecptns'),  # Precipitation is in clouds data
                fog_enabled=weather_data.get('enable_fog', False),
                dust_enabled=weather_data.get('enable_dust', False),
                visibility=visibility
            )
        except Exception as ex:
            self.log.warning(f"Failed to get weather info for server {server.name}: {ex}")
            return None

    async def get_srs_channels(self, server_name: str, nick: str) -> list[int]:
        srs: SRS | None = self.bot.cogs.get('SRS')
        if not srs:
            return []
        player = srs.eventlistener.srs_users.get(server_name, {}).get(nick)
        if player:
            return [x[0] for x in player.get('radios', [])]
        else:
            return []

    async def servers(self, request: Request, server_name: str | None = Query(default=None)) -> list[ServerInfo]:
        self.log.debug('Calling /servers')

        def filter_servers(servers: list[Server]):
            config = self.get_endpoint_config('servers')
            for s in servers:
                dirty = False
                for f in config.get('filter', []):
                    if re.match(f, s.name):
                        dirty = True
                        break
                if not dirty:
                    yield s

        servers = []
        reach = request.state.server_reach
        for server in filter_servers([s for s in self.bot.servers.values()
                                      if (not server_name or s.name == server_name) and (reach is None or s.name in reach)]):
            data: dict[str, Any] = {
                'name': server.name,
                'description': server.settings.get('description', ''),
                'status': server.status.value,
                'address': f"{server.node.public_ip}:{server.settings.get('port', 10308)}",
                'password': server.settings.get('password', ''),
                'restart_time': server.restart_time,
                'max_players': server.settings.get('maxPlayers', 16),
                'require_pure_clients': server.settings.get('require_pure_clients', False),
                'require_pure_models': server.settings.get('require_pure_models', False),
                'require_pure_scripts': server.settings.get('require_pure_scripts', False),
                'require_pure_textures': server.settings.get('require_pure_textures', False)
            }
            if server.current_mission:
                mission = data['mission'] = {}
                mission['name'] = server.current_mission.name
                uptime = mission['uptime'] = int(server.current_mission.mission_time)
                if isinstance(server.current_mission.date, datetime):
                    date = server.current_mission.date.timestamp()
                    real_time = date + server.current_mission.start_time + uptime
                    mission['date_time'] = str(datetime.fromtimestamp(real_time))
                else:
                    mission['date_time'] = '{} {}'.format(server.current_mission.date,
                                                          timedelta(seconds=server.current_mission.start_time + uptime))

                mission['theatre'] = server.current_mission.map
                blue = len(server.get_active_players(side=Side.BLUE))
                red = len(server.get_active_players(side=Side.RED))
                if server.current_mission.num_slots_blue:
                    mission['blue_slots'] = server.current_mission.num_slots_blue
                    mission['blue_slots_used'] = blue
                if server.current_mission.num_slots_red:
                    mission['red_slots'] = server.current_mission.num_slots_red
                    mission['red_slots_used'] = red
                if server.restart_time and not server.maintenance:
                    mission['restart_time'] = int(server.restart_time.timestamp())

            # add extensions
            if server.status in [Status.RUNNING, Status.PAUSED]:
                data['extensions'] = await server.render_extensions()
#                data['extensions'] = []
#                for extension in await server.render_extensions():
#                    ports = await server.run_on_extension(extension['_class'], 'get_ports')
#                    data['extensions'].append(extension | {
#                        "ports": {k: v.to_dict() for k,v in ports.items()}
#                    })
            else:
                data['extensions'] = []

            # add current players
            data['players'] = [PlayerEntry.model_validate({
                "nick": player.name,
                "side": player.side.name,
                "unit_type": player.unit_type if player.unit_type != '?' else "",
                "callsign": player.unit_callsign,
                "radios": await self.get_srs_channels(server.name, player.name)
            }) for player in server.get_active_players()]

            # add weather information
            config = self.get_endpoint_config('servers')
            include_weather = config.get('include_weather', True)
            if include_weather:
                data['weather'] = await self.get_weather_info(server)

            # validate the data against the schema and return it
            servers.append(ServerInfo.model_validate(data))

        return servers

    async def squadrons(self, limit: int = Query(default=None), offset: int = Query(default=0)):
        self.log.debug(f'Calling /squadrons with limit={limit}, offset={offset}')
        if limit:
            sql_part = f"LIMIT {limit} OFFSET {offset}"
        else:
            sql_part = ""
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                squadrons: list[SquadronInfo] = []
                async for row in await cursor.execute(f"""
                    SELECT * FROM squadrons 
                    ORDER BY name
                    {sql_part}
                """):
                    members = await self.squadron_members(row['name'])
                    role_obj = self.bot.get_role(row['role']) if row['role'] else None
                    squadrons.append(SquadronInfo.model_validate({
                        "name": row['name'],
                        "description": row['description'],
                        "image_url": row['image_url'],
                        "locked": row['locked'],
                        "role": role_obj.name if role_obj else None,
                        "members": members
                    }))
        return squadrons

    async def leaderboard(self, what: str, order: Literal['asc', 'desc'] = 'desc', query: str | None = None,
                          limit: int | None = 10, offset: int | None = 0, server_name: str | None = None):
        columns = {
            "kills": 3,
            "kills_pvp": 4,
            "deaths": 5,
            "kdr": 6,
            "deaths_pvp": 7,
            "kdr_pvp": 8,
            "playtime": 9,
            "credits": 10
        }
        try:
            order_column = columns[what]
        except KeyError:
            raise HTTPException(status_code=400, detail="Invalid ordering column supplied")

        # Use centralized server resolution
        resolved_server_name, _ = self.get_resolved_server(server_name)
        
        if resolved_server_name:
            where = "AND s.server_name = %(server_name)s"
        else:
            where = ""

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(f"""
                    WITH result_with_count AS (
                        SELECT p.name AS "nick", DATE_TRUNC('second', p.last_seen) AS "date", SUM(s.kills) AS "kills", 
                        SUM(s.pvp) AS "kills_pvp",
                        SUM(s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams + s.deaths_ground) AS "deaths", 
                        CASE WHEN SUM(s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams + s.deaths_ground) = 0 
                             THEN SUM(s.kills) 
                             ELSE ROUND(SUM(s.kills::DECIMAL) / SUM((s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams + s.deaths_ground)::DECIMAL), 2) 
                        END AS "kdr",
                        SUM(s.deaths_pvp) AS "deaths_pvp",
                        CASE WHEN SUM(s.deaths_pvp) = 0 
                             THEN SUM(s.pvp) ELSE ROUND(SUM(s.pvp::DECIMAL) / SUM(s.deaths_pvp::DECIMAL), 2) 
                        END AS "kdr_pvp",
                        SUM(playtime)::BIGINT AS playtime,
                        MAX(COALESCE(c.points, 0)) AS "credits",
                        COUNT(*) OVER () AS total_count
                        FROM mv_statistics s 
                        JOIN players p ON s.player_ucid = p.ucid 
                        LEFT OUTER JOIN credits c ON c.player_ucid = s.player_ucid
                        LEFT OUTER JOIN campaigns ca ON ca.id = c.campaign_id AND NOW() AT TIME ZONE 'utc' BETWEEN ca.start AND COALESCE(ca.stop, NOW() AT TIME ZONE 'utc')
                        WHERE 1=1
                        {where}
                        AND (%(query)s::text IS NULL OR p.name ILIKE %(query)s)
                        GROUP BY 1, 2 
                        ORDER BY {order_column} {order} 
                        LIMIT %(limit)s
                        OFFSET %(offset)s
                    )
                    SELECT ROW_NUMBER() OVER (ORDER BY {order_column} {order}) as row_num, * 
                    FROM result_with_count
                """, {"server_name": resolved_server_name, "query": f"%{query}%" if query else None,
                      "limit": limit, "offset": offset})
                rows = await cursor.fetchall()
                if not rows:
                    return LeaderBoard.model_validate({
                        'items': [],
                        'total_count': 0,
                        'offset': 0
                    })

                # get and remove total count
                total_count = rows[0]['total_count']
                for row in rows:
                    del row['total_count']

                return LeaderBoard.model_validate({
                    'items': rows,
                    'total_count': total_count,
                    'offset': offset
                })

    async def topkills(self, limit: int = Query(default=10), offset: int = Query(default=0),
                       server_name: str = Query(default=None)):
        self.log.debug(f'Calling /topkills with limit={limit}, server_name={server_name}')
        return (await self.leaderboard('kills', 'desc', None, limit, offset, server_name)).items

    async def topkdr(self, limit: int = Query(default=10), offset: int = Query(default=0),
                     server_name: str = Query(default=None)):
        self.log.debug(f'Calling /topkdr with limit={limit}, server_bane={server_name}')
        return (await self.leaderboard('kdr', 'desc', None, limit, offset, server_name)).items

    async def trueskill(self, limit: int = Query(default=10), offset: int = Query(default=0),
                        server_name: str = Query(default=None)):
        self.log.debug(f'Calling /trueskill with limit={limit}, server_name={server_name}')
        
        # Use centralized server resolution
        resolved_server_name, _ = self.get_resolved_server(server_name)
        
        if resolved_server_name:
            where = "AND s.server_name = %(server_name)s"
        else:
            where = ""
        
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(f"""
                    SELECT p.name AS "nick", DATE_TRUNC('second', p.last_seen) AS "date",
                    SUM(pvp) AS "kills_pvp", SUM(deaths_pvp) AS "deaths_pvp", t.skill_mu AS "TrueSkill" 
                    FROM mv_statistics s JOIN players p ON s.player_ucid = p.ucid
                    JOIN trueskill t ON t.player_ucid = p.ucid
                    WHERE 1=1
                    {where}
                    GROUP BY 1, 2, 5 ORDER BY 5 DESC 
                    LIMIT {limit} OFFSET {offset}
                """, {"server_name": resolved_server_name})
                return [Trueskill.model_validate(result) for result in await cursor.fetchall()]

    async def highscore(self, server_name: str = Query(default=None), period: str = Query(default='all'),
                        limit: int = Query(default=10)):
        self.log.debug(f'Calling /highscore with server_name="{server_name}", period="{period}", limit={limit}')
        highscore = {}
        flt = StatisticsFilter.detect(self.bot, period) or PeriodFilter(period)
        
        # Use centralized server resolution
        resolved_server_name, _ = self.get_resolved_server(server_name)
        
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                sql = """
                      SELECT p.name AS nick, DATE_TRUNC('second', p.last_seen) AS "date",
                             ROUND(SUM(EXTRACT(EPOCH FROM(COALESCE(s.hop_off, NOW() AT TIME ZONE 'UTC') - s.hop_on))))::BIGINT AS playtime
                      FROM statistics s,
                           players p,
                           missions m
                      WHERE p.ucid = s.player_ucid
                        AND s.mission_id = m.id
                      """
                if resolved_server_name:
                    sql += "AND m.server_name = %(server_name)s"
                sql += ' AND ' + flt.filter(self.bot)
                sql += f' GROUP BY 1, 2 ORDER BY 3 DESC LIMIT {limit}'
                await cursor.execute(sql, {"server_name": resolved_server_name})
                highscore['playtime'] = await cursor.fetchall()

                sql_parts = {
                    'Air Targets': 'SUM(s.kills_planes+s.kills_helicopters)',
                    'Ships': 'SUM(s.kills_ships)',
                    'Air Defence': 'SUM(s.kills_sams)',
                    'Ground Targets': 'SUM(s.kills_ground)',
                    'KD-Ratio': 'CASE WHEN SUM(deaths_planes + deaths_helicopters + deaths_ships + deaths_sams + '
                                'deaths_ground) = 0 THEN SUM(s.kills) ELSE SUM(s.kills::DECIMAL)/SUM((deaths_planes + '
                                'deaths_helicopters + deaths_ships + deaths_sams + deaths_ground)::DECIMAL) END',
                    'PvP-KD-Ratio': 'CASE WHEN SUM(s.deaths_pvp) = 0 THEN SUM(s.pvp) ELSE SUM(s.pvp::DECIMAL)/SUM('
                                    's.deaths_pvp::DECIMAL) END',
                    'Most Efficient Killers': 'SUM(s.kills::DECIMAL) / (SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on)))::DECIMAL / 3600.0)',
                    'Most Wasteful Pilots': 'SUM(s.crashes::DECIMAL) / (SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on)))::DECIMAL / 3600.0)'
                }

                for kill_type in sql_parts.keys():
                    sql = f"""
                        SELECT p.name AS nick, DATE_TRUNC('second', p.last_seen) AS "date",
                               {sql_parts[kill_type]} AS value 
                        FROM players p, statistics s, missions m 
                        WHERE s.player_ucid = p.ucid AND s.mission_id = m.id
                    """
                    if resolved_server_name:
                        sql += "AND m.server_name = %(server_name)s"
                    sql += ' AND ' + flt.filter(self.bot)
                    # only flighttimes of over an hour count for most efficient / wasteful
                    if not (flt.period and (flt.period in ['day', 'today', 'yesterday'] or flt.period.startswith(
                            'mission_id:'))) and kill_type in ['Most Efficient Killers', 'Most Wasteful Pilots']:
                        sql += f" AND EXTRACT(EPOCH FROM (COALESCE(s.hop_off, NOW() AT TIME ZONE 'UTC') - s.hop_on)) >= 3600"
                    sql += f' GROUP BY 1, 2 HAVING {sql_parts[kill_type]} > 0'
                    sql += f' ORDER BY 3 DESC LIMIT {limit}'

                    await cursor.execute(sql, {"server_name": resolved_server_name})
                    highscore[kill_type] = await cursor.fetchall()

        return Highscore.model_validate(highscore)

    async def getuser(self, nick: str = Form(None), discord_id: str = Form(None)):
        self.log.debug(f'Calling /getuser with nick="{nick}", discord_id="{discord_id}"')
        if not nick and not discord_id:
            raise HTTPException(status_code=400, detail="You must provide either nick or discord_id")

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                if discord_id:
                    query = """
                            SELECT ucid,
                                   discord_id,
                                   name                            AS "nick",
                                   DATE_TRUNC('second', last_seen) AS "date"
                            FROM players
                            WHERE discord_id = %s
                            AND length(ucid) > 4
                            ORDER BY 4 DESC
                            """
                    params = (discord_id,)
                else:
                    query = """
                            SELECT ucid,
                                   discord_id,
                                   name                            AS "nick",
                                   DATE_TRUNC('second', last_seen) AS "date"
                            FROM players
                            WHERE name ILIKE %s
                            ORDER BY 4 DESC
                            """
                    params = ('%' + nick + '%',)
                await cursor.execute(query, params)
                return [UserEntry.model_validate({
                    "ucid": result['ucid'],
                    "discord_id": result['discord_id'],
                    "nick": result["nick"],
                    "date": result["date"],
                    "current_server": await self.current_server(result["nick"], result["date"])
                }) for result in await cursor.fetchall()]

    async def weaponpk(self, nick: str = Form(...), date: str | None = Form(None),
                       server_name: str | None = Form(None)):
        self.log.debug(f'Calling /weaponpk with nick="{nick}", date="{date}", server_name="{server_name}"')
        ucid = await self.get_ucid(nick, date)
        
        # Use centralized server resolution
        resolved_server_name, _ = self.get_resolved_server(server_name)
        
        if resolved_server_name:
            join = "JOIN missions m ON ms.mission_id = m.id"
            where = "WHERE init_id = %(ucid)s AND weapon IS NOT NULL AND m.server_name = %(server_name)s"
        else:
            join = ""
            where = "WHERE init_id = %(ucid)s AND weapon IS NOT NULL"
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(f"""
                    SELECT x.weapon, x.shots, x.hits, 
                           ROUND(CASE WHEN x.shots = 0 THEN 0 ELSE x.hits / x.shots::DECIMAL END, 2) AS "pk"
                    FROM (
                        SELECT weapon, SUM(CASE WHEN event='S_EVENT_SHOT' THEN 1 ELSE 0 END) AS "shots", 
                               SUM(CASE WHEN event='S_EVENT_HIT' THEN 1 ELSE 0 END) AS "hits" 
                        FROM missionstats ms
                        {join}
                        {where}
                        GROUP BY weapon
                    ) x
                    ORDER BY 2 DESC
                """, {"ucid": ucid, "server_name": resolved_server_name})
                return [WeaponPK.model_validate(result) for result in await cursor.fetchall()]

    async def stats(self, nick: str = Form(...), date: str | None = Form(None),
                    server_name: str | None = Form(None), last_session: bool | None = Form(False)):
        self.log.debug(f'Calling /stats with nick="{nick}", date="{date}", server_name="{server_name}", '
                       f'last_session="{last_session}"')

        ucid = await self.get_ucid(nick, date)
        # Use centralized server resolution
        resolved_server_name, _ = self.get_resolved_server(server_name)
        
        if last_session:
            if resolved_server_name:
                where = "AND m.server_name = %(server_name)s"
            else:
                where = ""
            query = f"""
                SELECT COALESCE(ROUND(SUM(EXTRACT(EPOCH FROM(COALESCE(s.hop_off, NOW() AT TIME ZONE 'UTC') - s.hop_on)))), 0)::BIGINT AS playtime, 
                       COALESCE(SUM(s.kills), 0) as "kills", 
                       COALESCE(SUM(s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams + s.deaths_ground), 0) AS "deaths", 
                       COALESCE(SUM(s.pvp), 0) AS "kills_pvp", 
                       COALESCE(SUM(s.deaths_pvp), 0) AS "deaths_pvp",
                       COALESCE(SUM(s.kills_sams), 0) AS "kills_sams",
                       COALESCE(SUM(s.kills_ships), 0) AS "kills_ships",
                       COALESCE(SUM(s.kills_ground), 0) AS "kills_ground",
                       COALESCE(SUM(s.kills_planes), 0) AS "kills_planes",
                       COALESCE(SUM(s.kills_helicopters), 0) AS "kills_helicopters",
                       COALESCE(SUM(s.deaths_sams), 0) AS "deaths_sams",
                       COALESCE(SUM(s.deaths_ships), 0) AS "deaths_ships",
                       COALESCE(SUM(s.deaths_ground), 0) AS "deaths_ground",
                       COALESCE(SUM(s.deaths_planes), 0) AS "deaths_planes",
                       COALESCE(SUM(s.deaths_helicopters), 0) AS "deaths_helicopters",
                       COALESCE(SUM(s.takeoffs), 0) AS "takeoffs", 
                       COALESCE(SUM(s.landings), 0) AS "landings", 
                       COALESCE(SUM(s.ejections), 0) AS "ejections",
                       COALESCE(SUM(s.crashes), 0) AS "crashes", 
                       COALESCE(SUM(s.teamkills), 0) AS "teamkills"
                FROM statistics s JOIN missions m ON s.mission_id = m.id
                WHERE s.player_ucid = %(ucid)s
                {where}
            """
            if resolved_server_name:
                inner_query = f"AND m2.server_name = %(server_name)s"
            else:
                inner_query = ""
            query += f"""
                AND (s.player_ucid, s.mission_id) = (
                    SELECT player_ucid, max(mission_id) 
                    FROM statistics s1 JOIN missions m2 ON s1.mission_id = m2.id 
                    {inner_query}
                    WHERE player_ucid = %(ucid)s 
                    GROUP BY 1
                )
            """
        else:
            if resolved_server_name:
                where = "AND s.server_name = %(server_name)s"
            else:
                where = ""

            query = f"""
                SELECT COALESCE(SUM(playtime), 0)::BIGINT AS playtime, 
                       COALESCE(SUM(s.kills), 0) as "kills", 
                       COALESCE(SUM(s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams + s.deaths_ground), 0) AS "deaths", 
                       COALESCE(SUM(s.pvp), 0) AS "kills_pvp", 
                       COALESCE(SUM(s.deaths_pvp), 0) AS "deaths_pvp",
                       COALESCE(SUM(s.kills_sams), 0) AS "kills_sams",
                       COALESCE(SUM(s.kills_ships), 0) AS "kills_ships",
                       COALESCE(SUM(s.kills_ground), 0) AS "kills_ground",
                       COALESCE(SUM(s.kills_planes), 0) AS "kills_planes",
                       COALESCE(SUM(s.kills_helicopters), 0) AS "kills_helicopters",
                       COALESCE(SUM(s.deaths_sams), 0) AS "deaths_sams",
                       COALESCE(SUM(s.deaths_ships), 0) AS "deaths_ships",
                       COALESCE(SUM(s.deaths_ground), 0) AS "deaths_ground",
                       COALESCE(SUM(s.deaths_planes), 0) AS "deaths_planes",
                       COALESCE(SUM(s.deaths_helicopters), 0) AS "deaths_helicopters",
                       COALESCE(SUM(s.takeoffs), 0) AS "takeoffs", 
                       COALESCE(SUM(s.landings), 0) AS "landings", 
                       COALESCE(SUM(s.ejections), 0) AS "ejections",
                       COALESCE(SUM(s.crashes), 0) AS "crashes", 
                       COALESCE(SUM(s.teamkills), 0) AS "teamkills"
                FROM mv_statistics s
                WHERE s.player_ucid = %(ucid)s
                {where}
            """

        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, {"ucid": ucid, "server_name": resolved_server_name})
                data = await cursor.fetchone()
                if data:
                    data['kdr'] = round(data['kills'] / data['deaths'] if data['deaths'] > 0 else data['kills'], 2)
                    data['kdr_pvp'] = round(data['kills_pvp'] / data['deaths_pvp'] if data['deaths_pvp'] > 0 else data['kills_pvp'], 2)

                await cursor.execute("""
                                     SELECT slot AS "module", SUM(kills) AS "kills"
                                     FROM mv_statistics
                                     WHERE player_ucid = %s
                                     GROUP BY 1
                                     HAVING SUM(kills) > 1
                                     ORDER BY 2 DESC
                                     """, (ucid,))
                data['killsByModule'] = await cursor.fetchall()
                await cursor.execute("""
                                     SELECT slot AS "module",
                                            CASE
                                                WHEN SUM(deaths) = 0 THEN SUM(kills)
                                                ELSE ROUND(SUM(kills) / SUM(deaths::DECIMAL), 2) END AS "kdr"
                                     FROM mv_statistics
                                     WHERE player_ucid = %s
                                     GROUP BY 1
                                     HAVING SUM(kills) > 1
                                     ORDER BY 2 DESC
                                     """, (ucid,))
                data['kdrByModule'] = await cursor.fetchall()

        return PlayerStats.model_validate(data)

    async def modulestats(self, nick: str = Form(...), date: str | None = Form(None),
                          server_name: str | None = Form(None)):
        self.log.debug(f'Calling /modulestats with nick="{nick}", date="{date}", server_name="{server_name}"')

        ucid = await self.get_ucid(nick, date)
        # Use centralized server resolution
        resolved_server_name, _ = self.get_resolved_server(server_name)
        
        if resolved_server_name:
            where = "AND s.server_name = %(server_name)s"
        else:
            where = ""
        query = f"""
            SELECT s.slot AS "module", 
                   SUM(s.kills) AS "kills",
                   SUM(s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams + s.deaths_ground) AS "deaths",
                   CASE WHEN SUM(s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams + s.deaths_ground) = 0 
                        THEN SUM(s.kills) ELSE SUM(s.kills)::DECIMAL / SUM((s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams + s.deaths_ground)::DECIMAL) END AS "kdr",
                   SUM(s.playtime) AS "playtime"     
            FROM mv_statistics s
            WHERE s.player_ucid = %(ucid)s 
            {where}
            GROUP BY 1 
            ORDER BY 2 DESC
        """
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(query, {"ucid": ucid, "server_name": resolved_server_name})
                return [ModuleStats.model_validate(result) for result in await cursor.fetchall()]

    async def current_server(self, nick: str = Query(...), date: str | None = Query(None)) -> str | None:
        ucid = await self.get_ucid(nick, date)
        bus = ServiceRegistry.get(ServiceBus)
        for server in bus.servers.values():
            if server.get_player(ucid=ucid, active=True) is not None:
                return server.name
        return None

    async def player_info(self, nick: str = Form(...), date: str | None = Form(None),
                          server_name: str | None = Form(None)):
        self.log.debug(f'Calling /player_info with nick="{nick}", date="{date}", server_name="{server_name}"')
        player_info: dict[str, Any] = {
            'current_server': await self.current_server(nick, date),
            'overall': dict(await self.stats(nick, date, server_name, last_session=False)),
            'last_session': dict(await self.stats(nick, date, server_name, last_session=True)),
            'module_stats': await self.modulestats(nick, date, server_name)
        }
        # add credits
        try:
            player_info['credits'] = await self.credits(nick, date, None)
        except HTTPException:
            player_info['credits'] = None
        # add squadrons
        player_info['squadrons'] = await self.player_squadrons(nick, date)
        return PlayerInfo.model_validate(player_info)

    async def player_squadrons(self, nick: str = Form(...), date: str | None = Form(None)):
        self.log.debug(f'Calling /player_squadrons with nick="{nick}", date="{date}"')
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                ucid = await self.get_ucid(nick, date)
                await cursor.execute("""
                    SELECT name, image_url
                    FROM squadrons s JOIN squadron_members sm ON sm.squadron_id = s.id
                    WHERE sm.player_ucid = %s
                """, (ucid, ))
                return [PlayerSquadron.model_validate(result) for result in await cursor.fetchall()]

    async def credits(self, nick: str = Form(...), date: str | None = Form(None),
                      campaign: str | None = Form(default=None)):
        self.log.debug(f'Calling /credits with nick="{nick}", date="{date}", campaign="{campaign}"')
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                ucid = await self.get_ucid(nick, date)
                # if a campaign was passed, use that, else use the current running campaign
                if campaign:
                    where = "WHERE c.name = %(campaign)s"
                else:
                    where = "WHERE (now() AT TIME ZONE 'utc') BETWEEN c.start AND COALESCE(c.stop, now() AT TIME ZONE 'utc')"
                await cursor.execute(f"""
                    SELECT c.id, c.name, b.badge_name AS rank, b.badge_url AS badge, 
                           COALESCE(SUM(s.points), 0) AS credits 
                    FROM campaigns c 
                    LEFT OUTER JOIN credits s ON (c.id = s.campaign_id AND s.player_ucid = %(ucid)s) 
                    LEFT OUTER JOIN players_badges b ON (c.id = b.campaign_id AND b.player_ucid = %(ucid)s)
                    {where}
                    GROUP BY 1, 2, 3, 4
                """, {"ucid": ucid, "campaign": campaign})
                row = await cursor.fetchone()
                if not row:
                    raise HTTPException(
                        status_code=404,
                        detail=f"No credits found for player {nick}"
                    )
                return CampaignCredits.model_validate(row)

    async def traps(self, nick: str = Form(...), date: str | None = Form(None),
                    limit: int | None = Form(10), offset: int | None = Form(0),
                    server_name: str | None = Form(None)):
        self.log.debug(f'Calling /traps with nick="{nick}", date="{date}", server_name="{server_name}"')
        
        # Use centralized server resolution
        resolved_server_name, _ = self.get_resolved_server(server_name)
        
        try:
            async with self.apool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cursor:
                    ucid = await self.get_ucid(nick, date)
                    if resolved_server_name:
                        join = "JOIN missions m ON t.mission_id = m.id"
                        where = "WHERE t.player_ucid = %(ucid)s AND m.server_name = %(server_name)s"
                    else:
                        join = ""
                        where = "WHERE t.player_ucid = %(ucid)s"
                    await cursor.execute(f"""
                        SELECT t.id, t.unit_type, t.grade, t.comment, t.place, t.trapcase, t.wire, t.night, t.points, 
                               t.time, t.trapdata, t.tgroove, t.landingdist, t.wind
                        FROM traps t
                        {join}
                        {where}
                        ORDER BY time DESC 
                        LIMIT {limit} OFFSET {offset}
                    """, {"ucid": ucid, "server_name": resolved_server_name})
                    return [TrapEntry.model_validate(result) for result in await cursor.fetchall()]
        except UndefinedTable:
            raise HTTPException(status_code=500, detail="Greenieboard is not active on this server")

    async def traps_image(self, trap_id: int = Query(...)):
        self.log.debug(f'Calling /traps_image with trap_id="{trap_id}"')
        async with self.apool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute("SELECT trapsheet FROM traps WHERE id = %s", (trap_id, ))
                row: dict | None = await cursor.fetchone()
                if not row or not row[0]:
                    raise HTTPException(status_code=404, detail="Trap image not found")

                return Response(content=row[0], media_type="image/png")

    async def greenieboard(
            self,
            date: str | None = Form(None),
            server_name: str | None = Form(None)
    ):
        self.log.debug(f'Calling /greenieboard with date="{date}", server_name="{server_name}"')

        # Use centralized server resolution
        resolved_server_name, _ = self.get_resolved_server(server_name)

        try:
            async with self.apool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cursor:
                    if resolved_server_name:
                        extra_join = "JOIN missions m ON t.mission_id = m.id"
                        where = "WHERE m.server_name = %(server_name)s"
                    else:
                        extra_join = ""
                        where = ""

                    await cursor.execute(f"""
                        SELECT p.name AS nick, t.id, t.unit_type, t.grade, t.comment, t.place, 
                               t.trapcase, t.wire, t.night, t.points, t.time
                        FROM traps t
                        JOIN players p ON t.player_ucid = p.ucid
                        {extra_join}
                        {where}
                        ORDER BY p.name, t.time DESC
                    """, {"server_name": resolved_server_name})
                    rows = await cursor.fetchall()

            # Group traps by player name
            traps_by_nick: dict[str, list[TrapEntry]] = {}
            for row in rows:
                player_nick = row['nick']
                if player_nick not in traps_by_nick:
                    traps_by_nick[player_nick] = []
                traps_by_nick[player_nick].append(TrapEntry.model_validate({
                    "id": row['id'],
                    "unit_type": row['unit_type'],
                    "grade": row['grade'],
                    "comment": row['comment'],
                    "place": row['place'],
                    "trapcase": row['trapcase'],
                    "wire": row['wire'],
                    "night": row['night'],
                    "points": row['points'],
                    "time": row['time']
                }))

            # Return as GreenieboardResponse with players grouped by nick
            return GreenieboardResponse(
                players=[
                    GreenieboardEntry(
                        nick=player_nick,
                        traps=player_traps
                    )
                    for player_nick, player_traps in traps_by_nick.items()
                ]
            )
        except UndefinedTable:
            raise HTTPException(status_code=500, detail="Greenieboard is not active on this server")

    async def events(self,
                     ucid: str = Query(...),
                     start_time: datetime = Query(...),
                     end_time: datetime = Query(...),
                     event: str | None = Query(default=None),
                     init_type: str | None = Query(default=None),
                     offset: int | None = Query(default=0),
                     limit: int | None = Query(default=10)):
        where = ""
        if event:
            where += "AND event = %(event)s "
        if init_type:
            where += "AND init_type = %(init_type)s "
        if limit:
            sql_part = f"LIMIT {limit} OFFSET {offset}"
        else:
            sql_part = ""
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(f"""
                    SELECT mission_id, event, 
                           init_id, init_side, init_type, init_cat, 
                           target_id, target_side, target_type, target_cat,
                           weapon, place, comment, time
                    FROM missionstats 
                    WHERE (init_id = %(ucid)s or target_id = %(ucid)s)
                      AND time between %(start_time)s AND %(end_time)s
                      {where}
                      {sql_part}
                """, {"ucid": ucid, "start_time": start_time, "end_time": end_time,
                      "event": event, "init_type": init_type})
                return [EventEntry.model_validate(result) for result in await cursor.fetchall()]

    async def refuelings(self,
                         ucid: str = Query(...),
                         module: str | None = Query(default=None),
                         tanker: str | None = Query(default=None),
                         start_time: datetime | None = Query(default=None),
                         end_time: datetime | None = Query(default=None)):
        where = ""
        if start_time:
            where += " AND time >= %(start_time)"
        if end_time:
            where += " AND time <= %(end_time)"
        if module:
            where += " AND init_type = %(module)"
        if tanker:
            where += " AND tanker = %(tanker)"
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(f"""
                    SELECT init_type AS module, 
                         tanker,
                         COUNT(*) AS refuelings, 
                         ROUND(SUM(fuel_taken), 2) AS fuel_taken, 
                         ROUND(AVG(fuel_taken), 2) avg_fuel, 
                         ROUND(AVG(transfer_time), 2) avg_time,
                         SUM(CASE WHEN COALESCE(transfer_complete, TRUE) IS TRUE THEN 1 ELSE 0 END) completed_transfers
                    FROM refuelingstats 
                    WHERE init_id = %(ucid)s
                    {where}
                    GROUP BY 1, 2
                    ORDER BY 3 DESC
                """, {"ucid": ucid, "module": module, "tanker": tanker, "start_time": start_time, "end_time": end_time})
                return [RefuelingEntry.model_validate(result) for result in await cursor.fetchall()]


    async def squadron_members(self, name: str = Form(...)):
        self.log.debug(f'Calling /squadron_members with name="{name}"')
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("""
                    SELECT p.ucid, 
                           p.discord_id, 
                           p.name AS "nick", 
                           DATE_TRUNC('second', p.last_seen) AS "date"  
                    FROM players p JOIN squadron_members sm ON sm.player_ucid = p.ucid
                                   JOIN squadrons s ON sm.squadron_id = s.id
                    WHERE s.name = %s
                """, (name, ))
                return [UserEntry.model_validate({
                    "ucid": result['ucid'],
                    "discord_id": result['discord_id'],
                    "nick": result["nick"],
                    "date": result["date"],
                    "current_server": await self.current_server(result["nick"], result["date"])
                }) for result in await cursor.fetchall()]

    async def squadron_credits(self, name: str = Form(...), campaign: str = Form(default=None)):
        self.log.debug(f'Calling /squadron_credits with name="{name}"')
        # if a campaign was passed, use that, else use the current running campaign
        if campaign:
            where = "WHERE c.name = %(campaign)s"
        else:
            where = "WHERE (now() AT TIME ZONE 'utc') BETWEEN c.start AND COALESCE(c.stop, now() AT TIME ZONE 'utc')"
        async with self.apool.connection() as conn:
            cursor = await conn.execute(f"""
                SELECT c.id, c.name
                FROM campaigns c 
                LEFT OUTER JOIN squadron_credits s ON c.id = s.campaign_id
                JOIN squadrons s2 ON s.squadron_id = s2.id
                {where} 
                AND s2.name = %(name)s
            """, {"name": name, "campaign": campaign})
            row = await cursor.fetchone()
            if not row:
                raise HTTPException(
                    status_code=404,
                    detail=f"Squadron {name} does not have any credits"
                )
            squadron = utils.get_squadron(node=self.node, name=name)
            squadron_obj = await DataObjectFactory().new(Squadron, node=self.node, name=squadron['name'],
                                                         campaign_id=row[0]).prep()
            return SquadronCampaignCredit.model_validate({"campaign": row[1], "credits": squadron_obj.points})

    async def linkme(self,
                     discord_id: str = Form(..., description="Discord user ID (snowflake)",
                                            examples=["123456789012345678"]),
                     force: bool = Form(False, description="Force the operation")):

        async def create_token() -> str:
            while True:
                try:
                    token = str(1000 + secrets.randbelow(9000))
                    await cursor.execute("""
                        INSERT INTO players (ucid, discord_id, last_seen)
                        VALUES (%s, %s, NOW() AT TIME ZONE 'utc')
                    """, (token, discord_id))
                    return token
                except psycopg.errors.UniqueViolation:
                    pass

        self.log.debug(f'Calling /link with discord_id="{discord_id}", force="{force}"')
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:

                # Check if discord_id exists
                await cursor.execute("SELECT ucid, last_seen FROM players WHERE discord_id = %s", (discord_id,))
                result = await cursor.fetchone()

                rc = 0
                token = None
                now = datetime.now(tz=timezone.utc)

                if result:
                    ucid, last_seen = result

                    if len(ucid) == 4:  # UCID is stored as a 4-character string
                        # Linking already in progress
                        token = ucid
                        rc |= BIT_LINK_IN_PROGRESS
                        if force:
                            rc |= BIT_FORCE_OPERATION
                            await cursor.execute("""
                                UPDATE players 
                                SET last_seen = (NOW() AT TIME ZONE 'utc') 
                                WHERE discord_id = %s
                            """, (discord_id, ))
                            expiry_timestamp = (now + timedelta(hours=48)).isoformat()
                        else:
                            expiry_timestamp = (last_seen + timedelta(hours=48)).isoformat()
                    else:
                        # User already linked
                        rc |= BIT_USER_LINKED
                        if force:
                            rc |= BIT_FORCE_OPERATION
                            token = await create_token()
                            expiry_timestamp = (now + timedelta(hours=48)).isoformat()
                        else:
                            expiry_timestamp = None
                else:
                    token = await create_token()
                    expiry_timestamp = (datetime.now() + timedelta(hours=48)).isoformat()
                    # Set bit_field for a new user
                    rc = 0  # Default bit_field for new user
                    if force:
                        rc |= BIT_FORCE_OPERATION  # Set force operation flag

        return LinkMeResponse.model_validate({
            "token": token,
            "timestamp": expiry_timestamp,
            "rc": rc
        })

    # ------------------------------------------------------------------------------------ site statistics

    async def _stats_scope(self, server_name: str | None) -> SimpleNamespace:
        """The server set a statistics read is scoped to: one server, or every server with a recorded mission.

        The site_reads functions read only ``servers`` from their site context. Without a server name the
        scope is every server the database knows, live or not, so a renamed or retired server still counts.
        A server name is accepted when the server is configured or has a recorded mission, else 404.
        """
        if server_name:
            name = self.resolve_server_name(server_name)
            if name not in self.bot.servers:
                async with self.apool.connection() as conn:
                    cursor = await conn.execute("SELECT 1 FROM missions WHERE server_name = %s LIMIT 1", (name,))
                    if not await cursor.fetchone():
                        raise HTTPException(status_code=404, detail=f"Server '{server_name}' not found.")
            return SimpleNamespace(servers=frozenset({name}))
        async with self.apool.connection() as conn:
            cursor = await conn.execute("SELECT DISTINCT server_name FROM missions")
            return SimpleNamespace(servers=frozenset(row[0] for row in await cursor.fetchall() if row[0]))

    @staticmethod
    def _stats_ucid(ucid: str) -> str:
        """A UCID parameter without its surrounding blanks; a blank one is a 422, not an empty read."""
        wanted = ucid.strip()
        if not wanted:
            raise HTTPException(status_code=422, detail="ucid must not be blank.")
        return wanted

    async def _stats_call(self, coro):
        """Run a site_reads call; a missing statistics view is a 503, not a 500."""
        try:
            return await coro
        except UndefinedTable as ex:
            self.log.warning(f"RestAPI: statistics view missing: {ex}")
            raise HTTPException(status_code=503,
                                detail="Statistics are not available yet, the statistics views are missing.")

    async def stats_community(self, server_name: str | None = Query(default=None)) -> StatsCommunity:
        scope = await self._stats_scope(server_name)
        return StatsCommunity.model_validate(await self._stats_call(site_reads.community_totals(scope, self.apool)))

    async def stats_activity(self, window: str = Query(default=site_reads.DEFAULT_ACTIVITY_WINDOW),
                             server_name: str | None = Query(default=None)) -> StatsActivity:
        scope = await self._stats_scope(server_name)
        return StatsActivity.model_validate(
            await self._stats_call(site_reads.activity_over_time(scope, self.apool, window)))

    async def stats_hours(self, server_name: str | None = Query(default=None)) -> StatsHours:
        scope = await self._stats_scope(server_name)
        return StatsHours.model_validate(await self._stats_call(site_reads.hours_of_day(scope, self.apool)))

    async def stats_aircraft(self, limit: int = Query(default=site_reads.AIRCRAFT_ROWS, ge=1, le=50),
                             server_name: str | None = Query(default=None)) -> StatsAircraft:
        scope = await self._stats_scope(server_name)
        return StatsAircraft.model_validate(
            await self._stats_call(site_reads.top_aircraft(scope, self.apool, limit)))

    async def stats_leaderboard(self, metric: str = Query(default="playtime"), period: str = Query(default="all"),
                                offset: int = Query(default=0, ge=0), sort: str | None = Query(default=None),
                                direction: Literal['asc', 'desc'] | None = Query(default=None),
                                server_name: str | None = Query(default=None)) -> StatsLeaderboard:
        scope = await self._stats_scope(server_name)
        return StatsLeaderboard.model_validate(await self._stats_call(
            site_reads.leaderboard(scope, self.apool, metric=metric, period=period, offset=offset, sort=sort,
                                   direction=direction)))

    async def stats_pilot(self, ucid: str = Query(..., min_length=1), period: str = Query(default="quarter"),
                          server_name: str | None = Query(default=None)) -> StatsPilot:
        ucid = self._stats_ucid(ucid)
        scope = await self._stats_scope(server_name)
        profile = await self._stats_call(site_reads.pilot_profile(scope, self.apool, ucid))
        if not profile.get("found"):
            raise HTTPException(status_code=404, detail=f"Pilot '{ucid}' has no session on these servers.")
        standing, progress = await self._stats_call(asyncio.gather(
            site_reads.pilot_standing(scope, self.apool, ucid, period),
            site_reads.pilot_progress(scope, self.apool, ucid, period)))
        return StatsPilot.model_validate({"profile": profile, "standing": standing, "progress": progress})

    async def stats_carrier(self, airframe: str | None = Query(default=None),
                            server_name: str | None = Query(default=None)) -> StatsCarrierBoard:
        scope = await self._stats_scope(server_name)
        board = await self._stats_call(site_reads.carrier_board(scope, self.apool, airframe or None))
        if board is None:
            raise HTTPException(status_code=404, detail="No carrier data: the GreenieBoard plugin's table is missing.")
        return StatsCarrierBoard.model_validate(board)

    async def stats_carrier_pilot(self, ucid: str = Query(..., min_length=1), offset: int = Query(default=0, ge=0),
                                  server_name: str | None = Query(default=None)) -> StatsCarrierRecord:
        ucid = self._stats_ucid(ucid)
        scope = await self._stats_scope(server_name)
        record = await self._stats_call(site_reads.carrier_record(scope, self.apool, ucid, offset))
        if record is None:
            raise HTTPException(status_code=404, detail="No carrier data: the GreenieBoard plugin's table is missing.")
        return StatsCarrierRecord.model_validate(record)

    async def stats_squadrons(self, server_name: str | None = Query(default=None)) -> list[StatsSquadron]:
        scope = await self._stats_scope(server_name)
        rows = await self._stats_call(site_reads.squadrons(scope, self.apool))
        return [StatsSquadron.model_validate(row) for row in rows]

    async def stats_squadron(self, squadron_id: int = Query(...),
                             server_name: str | None = Query(default=None)) -> StatsSquadronDetail:
        scope = await self._stats_scope(server_name)
        detail = await self._stats_call(site_reads.squadron_detail(scope, self.apool, squadron_id))
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Squadron {squadron_id} not found.")
        return StatsSquadronDetail.model_validate(detail)


async def setup(bot: DCSServerBot):
    if 'userstats' not in bot.plugins:
        raise PluginRequiredError('userstats')
    await bot.add_cog(RestAPI(bot))
