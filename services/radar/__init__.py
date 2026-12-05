"""The radar package: the track store, the per-node reader service and the map assets.

``RadarService`` is re-exported lazily so importing ``services.radar.tracks`` alone — the pure store,
which pulls in nothing but ``core.tacview.models`` — never drags the service stack in with it.
"""

__all__ = ["RadarService"]


def __getattr__(name: str):
    if name == "RadarService":
        from .service import RadarService

        return RadarService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
