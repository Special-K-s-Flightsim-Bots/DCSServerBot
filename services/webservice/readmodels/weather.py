"""The running mission's weather, shaped once — the figures a page and a ``/api/v1`` read report.

:func:`weather_payload` answers ONE dict of raw figures (temperature, pressure, visibility, clouds
and the three wind levels) or ``None`` when neither the mission object nor the game server's own
reply carries a weather block. Every caller that renders or returns weather calls it: the public
site's server page (:func:`services.webservice.site_reads.live_read`) and the mission plugin's
``read_live_weather`` action, so the two cannot describe the same mission differently.

THE MISSION OBJECT IS THE FIRST SOURCE. ``Mission.weather`` and ``Mission.clouds`` are dicts in a
process that holds the mission's own data; a process holding a COPY of the mission has them empty,
which is what the ``answer`` argument is for: the game server's ``getWeatherInfo`` reply, used only
to fill a block the mission object does not carry.

THE LIVE ``getFog`` READING IS THE VISIBILITY when the server answered one — DYNAMIC weather moves
it after the mission starts — and the mission's own figure is the fallback.

Nothing here awaits, sends or imports the bot: the shaping reads plain (duck-typed) attributes and
dicts, so a page renders with ``bot = None``.
"""
from __future__ import annotations

from typing import Any

from .access import text

__all__ = ["FOG_TIMEOUT", "weather_payload"]

#: How long a caller's ``getFog`` RPC may take, in seconds. The bound lives beside the shaping
#: because the reading only REFINES the visibility figure — the weather itself is already in memory
#: — so a silent node costs this bound and nothing else.
FOG_TIMEOUT = 5.0


def _float(value: Any) -> float | None:
    """*value* as a float, or ``None`` — a tolerant read of a DCS-reported number."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> int | None:
    """*value* as an int, or ``None`` — a tolerant read of a DCS-reported count."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _mission(server: Any) -> Any:
    """The server's current mission object, or ``None``."""
    return getattr(server, "current_mission", None) if server is not None else None


def _wind_level(branch: Any) -> dict | None:
    """One wind level as ``{"dir", "speed"}``, or ``None`` when either figure is missing."""
    if not isinstance(branch, dict):
        return None
    direction = _float(branch.get("dir"))
    speed = _float(branch.get("speed"))
    if direction is None or speed is None:
        return None
    return {"dir": direction, "speed": speed}


def weather_payload(server: Any, fog: Any, answer: Any = None) -> dict | None:
    """The mission's weather as raw figures, or ``None`` when it reports no weather block.

    ``fog`` is the game server's live ``getFog`` reading (when it answered one) and becomes the
    visibility, because DYNAMIC weather moves it after the mission starts; the mission's own figure
    is the fallback. ``answer`` is the game server's own ``getWeatherInfo`` reply, used only when the
    mission object in THIS process carries no weather.

    A PARTIAL block answers a PARTIAL dict: every figure the mission does not report is ``None``,
    and each wind level is ``None`` on its own. ``None`` is answered only when there is neither a
    weather nor a clouds block at all — the one state that means "this mission states no weather".
    """
    mission = _mission(server)
    weather = getattr(mission, "weather", None) if mission is not None else None
    clouds = getattr(mission, "clouds", None) if mission is not None else None
    weather = weather if isinstance(weather, dict) else {}
    clouds = clouds if isinstance(clouds, dict) else {}
    if answer is not None and isinstance(answer, dict):
        remote_weather = answer.get("weather")
        remote_clouds = answer.get("clouds")
        if not weather and isinstance(remote_weather, dict):
            weather = remote_weather
        if not clouds and isinstance(remote_clouds, dict):
            clouds = remote_clouds
    if not weather and not clouds:
        return None
    raw_wind = weather.get("wind")
    wind = raw_wind if isinstance(raw_wind, dict) else {}
    raw_visibility = weather.get("visibility")
    visibility = (_float(raw_visibility.get("distance"))
                  if isinstance(raw_visibility, dict) else None)
    live_visibility = False
    if isinstance(fog, dict) and fog.get("visibility") is not None:
        measured = _float(fog.get("visibility"))
        if measured is not None:
            visibility, live_visibility = measured, True
    raw_preset = clouds.get("preset")
    preset = raw_preset if isinstance(raw_preset, dict) else {}
    raw_season = weather.get("season")
    temperature = (_float(raw_season.get("temperature"))
                   if isinstance(raw_season, dict) else None)
    return {
        "temperature": temperature,
        "qnh_mmhg": _float(weather.get("qnh")),
        "visibility": visibility,
        "live_visibility": live_visibility,
        "clouds": {"preset": text(preset.get("readableName")).split("/")[-1].strip(),
                   "base": _float(clouds.get("base")),
                   "density": _int(clouds.get("density")),
                   "thickness": _float(clouds.get("thickness"))},
        "wind": {"ground": _wind_level(wind.get("atGround")),
                 "low": _wind_level(wind.get("at2000")),
                 "high": _wind_level(wind.get("at8000"))},
    }
