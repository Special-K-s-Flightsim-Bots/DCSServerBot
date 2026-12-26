"""The radar's fog of war: one rule table, evaluated on the server, pure.

A connection resolves a ``Viewer`` (who is asking) and a ``MissionView`` (what the mission enforces),
and this module turns the pair into one ``Filter`` — a value that names the sides, the ids and
whether weapons may be drawn. ``filter_frame`` applies a ``Filter`` to a built frame payload, so no
call path can serialise a store it may not show: the store is never reachable from a request except
through a filtered frame.

Four rules hold everywhere in here:

- the mission's view is the CEILING and the operator's policy is the FLOOR: the two are combined
  with the stricter of the two, never with ``or``;
- an unknown ``optionsView`` value fails closed to map-only, and an extended table whose pilot entry
  hides a unit layer the radar cannot name degrades to allies-only;
- trails travel inside their track and are therefore dropped with it, and a weapon is filtered by
  its own ``Color`` because a projectile carries no pilot;
- ``Color`` is absolute and ``Coalition`` is relative to the exporter's own viewpoint, so the side
  of a track is read from its colour and never from ``Coalition``.

Nothing here reads a file, a clock, a socket or the config system: a caller hands over the mission's
stored value and the ``viewers:`` block, and gets a value back.
"""

from __future__ import annotations

import logging

from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Sequence

from services.radar.tracks import side_of

__all__ = [
    "ALL",
    "ALLIES",
    "ALL_SIDES",
    "ANONYMOUS",
    "DECISIONS",
    "DEGRADED",
    "EXTENDED",
    "F10_FALLBACK",
    "GCI",
    "LABELS",
    "MAP",
    "NONE_ENFORCED",
    "OPTIONS_VIEW",
    "OWN",
    "PUBLIC_LABELS",
    "ROLE_ORDER",
    "SIDES",
    "SIGNED_IN",
    "SLOTTED",
    "UNSLOTTED",
    "Filter",
    "MissionView",
    "Policy",
    "Viewer",
    "filter_for",
    "grant_side",
    "filter_frame",
    "mission_view",
    "pilot_decision",
    "viewer_for_player",
]

log = logging.getLogger(__name__)

#: The normalised mission views. ``extended`` is the mission's own per-role table, ``downgraded`` an
#: extended table the radar refuses to interpret, and ``none`` a mission that stores no view at all.
ALL = "all"
ALLIES = "allies"
OWN = "own"
MAP = "map"
EXTENDED = "extended"
DEGRADED = "downgraded"
NONE_ENFORCED = "none"

#: Every decision this module can hold, in the order the design note lists the stored values.
DECISIONS = (ALL, ALLIES, OWN, MAP, EXTENDED, DEGRADED, NONE_ENFORCED)

#: Stored ``optionsView`` value -> normalised view. Two spelling pairs are DCS's own ambiguity
#: between the "Allies Only" and "Fog of War" menu entries, and both mean the allies picture.
OPTIONS_VIEW = {
    "optview_all": ALL,
    "optview_allies": ALLIES,
    "optview_onlyallies": ALLIES,
    "optview_myaircraft": OWN,
    "optview_onlymap": MAP,
    "optview_extended": EXTENDED,
}

#: ``viewers.f10_fallback`` -> the decision it stands for, read when the mission enforces none.
F10_FALLBACK = {"all": ALL, "allies_only": ALLIES, "own": OWN, "map": MAP}

#: ``viewers.unslotted`` -> the values a viewer who is NOT in a slot (signed in or not) can be
#: shown. ``mission`` follows the mission's own F10 view: ``All`` shows everything and every
#: narrower view shows the map only. ``all`` / ``blue`` / ``red`` are the operator's override and
#: widen past the mission's view to that picture for every unslotted viewer.
UNSLOTTED = ("mission", ALL, "blue", "red")

#: The sentence the page prints for the operator's ``viewers.unslotted`` override pictures.
PUBLIC_LABELS = {
    ALL: "All tracks (public)",
    "blue": "Blue tracks only (public)",
    "red": "Red tracks only (public)",
}

#: ``viewers.gci.view`` -> what the controller grant widens to.
GCI_VIEW = {"all": ALL, "allies": ALLIES}

#: The track sides a filter can name. ``weapon`` and ``unknown`` are what a colour outside these
#: three reads as, and they are never in a filter's side set (see ``Filter.allows_weapon``).
SIDES = ("blue", "red", "neutral")
ALL_SIDES = frozenset(SIDES)

#: The six rows of ``optionsViewExtended``, in the editor's own role order. The pilot entry is the
#: only one v1 interprets.
ROLE_ORDER = ("pilot", "jtac", "tactical_commander", "observer", "spectator", "airboss")

#: The sentence the page prints for each decision, so a viewer who sees nothing knows why.
LABELS = {
    ALL: "All tracks",
    ALLIES: "Fog of war - allies only",
    OWN: "Fog of war - your aircraft only",
    MAP: "Fog of war - map only",
}

#: The four viewer kinds. ``signed_in`` is someone with an identity and no slot: a spectator.
ANONYMOUS = "anonymous"
SIGNED_IN = "signed_in"
SLOTTED = "slotted"
GCI = "gci"

#: The sides a ``Player`` can sit on and still be "in a slot". ``Side.NEUTRAL``/``UNKNOWN`` are not
#: slots: a player on one is a spectator who picked the neutrals, not an ally.
SLOT_SIDES = ("blue", "red")


# --------------------------------------------------------------------------- #
# The mission's view


@dataclass(frozen=True, slots=True)
class MissionView:
    """One mission's F10 view, normalised: the decision, plus the extended table when it has one."""

    decision: str
    stored: str | None = None
    extended: tuple[dict, ...] = ()
    detail: str = ""

    @property
    def enforced(self) -> bool:
        """Whether the mission states a view at all; ``False`` means the config fallback applies."""
        return self.stored is not None

    def role(self, index: int) -> dict | None:
        """One ``optionsViewExtended`` row by role index, or ``None`` when the mission has no row."""
        return self.extended[index] if 0 <= index < len(self.extended) else None

    @property
    def pilot(self) -> dict | None:
        return self.role(ROLE_ORDER.index("pilot"))


def _rows(extended: Any) -> tuple[dict, ...]:
    """``optionsViewExtended`` in the mission's own order, whether Lua wrote a list or a 1-based map."""
    if not extended:
        return ()
    if isinstance(extended, Mapping):
        ordered = sorted(extended, key=_key)
        return tuple(dict(extended[key]) for key in ordered if isinstance(extended[key], Mapping))
    if isinstance(extended, Sequence) and not isinstance(extended, (str, bytes)):
        return tuple(dict(row) for row in extended if isinstance(row, Mapping))
    return ()


def _key(key: Any) -> tuple[int, Any]:
    """A Lua table key as a sort key: numeric keys in numeric order, anything else after them."""
    text = str(key)
    return (0, int(text)) if text.lstrip("-").isdigit() else (1, text)


def _mask(entry: Mapping[str, Any]) -> dict[int, bool]:
    """An entry's ``visibleUnitLayersMask`` as index -> visible, whether Lua wrote 15 bools or a map.

    Index 1 is the first layer. A missing mask answers an empty map, which ``pilot_hides_layers``
    reads as "not proven clean" — the fail-closed direction.
    """
    mask = entry.get("visibleUnitLayersMask")
    if isinstance(mask, Mapping):
        return {int(key) if str(key).lstrip("-").isdigit() else -1: bool(value)
                for key, value in mask.items()}
    if isinstance(mask, Sequence) and not isinstance(mask, (str, bytes)):
        return {index + 1: bool(value) for index, value in enumerate(mask)}
    return {}


def pilot_hides_layers(entry: Mapping[str, Any] | None) -> bool:
    """Whether an extended table's pilot row hides a unit layer the radar cannot name.

    The mask's 15 indices are undocumented: a ``false`` in one of them could be exactly the enemy
    layer, so any hidden layer (or no mask at all) is unprovable and answers ``True``.
    """
    if entry is None:
        return True
    mask = _mask(entry)
    return not mask or not all(mask.values())


def mission_view(options_view: Any, extended: Any = None, *, server: str = "") -> MissionView:
    """Normalise one mission's stored ``optionsView`` (and extended table) into a ``MissionView``.

    ``options_view`` is the value a ``MizFile.options_view`` property answered. ``None``/empty is
    ``NONE_ENFORCED`` — the mission stores no view, so ``viewers.f10_fallback`` decides. A value
    outside :data:`OPTIONS_VIEW` is unknown to this build: the mission becomes map-only and the
    server is named in one warning, because a guess here is a leak.
    """
    rows = _rows(extended)
    stored = None if options_view is None else str(options_view).strip().lower()
    if not stored:
        return MissionView(NONE_ENFORCED, None, rows, "the mission enforces no F10 view")
    decision = OPTIONS_VIEW.get(stored)
    if decision is None:
        log.warning(f"Radar: {server or 'mission'}: unknown optionsView {stored!r} - this mission is "
                    f"treated as map-only until the value is known.")
        return MissionView(MAP, stored, rows, f"unknown optionsView {stored!r}")
    if decision != EXTENDED:
        return MissionView(decision, stored, rows)
    pilot = rows[ROLE_ORDER.index("pilot")] if rows else None
    if pilot_hides_layers(pilot):
        log.warning(f"Radar: {server or 'mission'}: optionsViewExtended hides a unit layer the radar "
                    f"cannot name - this mission is treated as allies-only.")
        return MissionView(DEGRADED, stored, rows, "extended hides an unnamed unit layer")
    return MissionView(EXTENDED, stored, rows)


def pilot_decision(view: MissionView) -> str:
    """The decision the extended table's pilot row states; allies-only when it cannot be read.

    A row's ``f10ViewOption`` is one of the stored ``optview_*`` values. ``extended`` inside an
    extended table is not a shape DCS writes, and any unknown value degrades to allies-only.
    """
    entry = view.pilot if isinstance(view, MissionView) else None
    if not isinstance(entry, Mapping):
        return ALLIES
    option = entry.get("f10ViewOption")
    if option is None:
        return ALLIES
    decision = OPTIONS_VIEW.get(str(option).strip().lower())
    return decision if decision in (ALL, ALLIES, OWN, MAP) else ALLIES


# --------------------------------------------------------------------------- #
# Who is asking


@dataclass(frozen=True, slots=True)
class Viewer:
    """One connection's identity: what it is, which side it sits on, and which ids are its own."""

    kind: str = ANONYMOUS
    side: str | None = None
    unit_ids: frozenset[int] = frozenset()
    name: str = ""

    @property
    def slotted(self) -> bool:
        """Whether this viewer sits in a slot on a coalition: the only kind that has a side."""
        return self.kind == SLOTTED and self.side in SLOT_SIDES


def viewer_for_player(player: Any, *, unit_ids: Iterable[int] = (),
                      name: str = "") -> Viewer:
    """The viewer one ``Player`` row describes: in a slot only when ``active`` AND on a side.

    ``Player.active`` is the whole difference between a pilot and a spectator, and a spectator picks
    a coalition — so ``side`` alone would put every spectator inside that side's picture.
    """
    side = _side_name(getattr(player, "side", None))
    if getattr(player, "active", False) and side in SLOT_SIDES:
        return Viewer(kind=SLOTTED, side=side, unit_ids=frozenset(unit_ids), name=name)
    return Viewer(kind=SIGNED_IN, name=name)


def _side_name(value: Any) -> str | None:
    """A ``Side`` enum, its name, or its string spelling as one of :data:`SIDES`; else ``None``."""
    name = getattr(value, "name", value)
    text = str(name).strip().lower() if name is not None else ""
    return text if text in SLOT_SIDES else None


# --------------------------------------------------------------------------- #
# The operator's policy


@dataclass(frozen=True, slots=True)
class Policy:
    """The ``viewers:`` block of ``radar.yaml``, normalised. Defaults are the schema's defaults."""

    unslotted: str = "mission"
    f10_fallback: str = ALLIES
    gci_view: str = ALL
    gci_roles: frozenset[str] = frozenset()
    gci_ucids: frozenset[str] = frozenset()
    #: side-specific grants: ``{"blue": {roles}, "red": {roles}}``. A controller granted one side
    #: sees the whole picture but reads a callsign only for that side; the other side is a type.
    gci_sides: Mapping[str, frozenset[str]] = field(default_factory=dict)
    gci_side_ucids: Mapping[str, frozenset[str]] = field(default_factory=dict)

    @classmethod
    def from_config(cls, settings: Mapping[str, Any] | None) -> "Policy":
        """Read the ``viewers:`` block of one instance's effective settings.

        An unknown value cannot reach here through the schema; it is mapped to the default rather
        than raised, because a bad policy line must not stop the page from being served.
        """
        block = settings.get("viewers") if isinstance(settings, Mapping) else None
        if not isinstance(block, Mapping):
            block = {}
        unslotted = str(block.get("unslotted", "mission")).strip().lower()
        fallback = str(block.get("f10_fallback", "allies_only")).strip().lower()
        gci = block.get("gci") if isinstance(block.get("gci"), Mapping) else {}
        grant = str(gci.get("view", "all")).strip().lower()
        sides = {side: _names(_side_block(gci, side).get("roles"))
                 for side in SLOT_SIDES}
        side_ucids = {side: _names(_side_block(gci, side).get("ucids"))
                      for side in SLOT_SIDES}
        return cls(
            unslotted=unslotted if unslotted in UNSLOTTED else "mission",
            f10_fallback=F10_FALLBACK.get(fallback, ALLIES),
            gci_view=GCI_VIEW.get(grant, ALL),
            gci_roles=_names(gci.get("roles")),
            gci_ucids=_names(gci.get("ucids")),
            gci_sides={side: names for side, names in sides.items() if names},
            gci_side_ucids={side: names for side, names in side_ucids.items() if names},
        )


def _side_block(gci: Mapping[str, Any], side: str) -> Mapping[str, Any]:
    """One side of the grant, accepted both as a mapping and as a bare list of roles."""
    block = gci.get(side)
    if isinstance(block, Mapping):
        return block
    return {"roles": block} if block else {}


def _names(values: Any) -> frozenset[str]:
    """Role names or UCIDs as a comparable set: stripped and case-folded, because a role name typed
    into YAML in another case is the same role."""
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(str(value).strip().casefold() for value in values if str(value).strip())


def grant_side(roles: Iterable[str] = (), ucids: Iterable[str] = (),
               policy: Policy | None = None) -> str | None:
    """Which side a controller grant names, ``"*"`` for a grant with no side, else ``None``.

    A blue controller and a red controller are two different jobs: the grant widens the picture for
    both, but only the holder's own side keeps its callsigns (see ``Filter.side``).
    """
    policy = policy or Policy()
    names, ids = _names(roles), _names(ucids)
    for side in SLOT_SIDES:
        if names & policy.gci_sides.get(side, frozenset()):
            return side
        if ids & policy.gci_side_ucids.get(side, frozenset()):
            return side
    if not policy.gci_roles and not policy.gci_ucids:
        return None
    if names & policy.gci_roles or ids & policy.gci_ucids:
        return "*"
    return None


def holds_grant(roles: Iterable[str] = (), ucids: Iterable[str] = (),
                policy: Policy | None = None) -> bool:
    """Whether these role names or UCIDs carry the controller grant.

    The grant is the widening exception to the mission's own F10 view, so it is decided on the
    identity's live roles — the same names the console's capability map is declared against — and
    never on anything the client sends.
    """
    return grant_side(roles, ucids, policy) is not None


# --------------------------------------------------------------------------- #
# The filter


@dataclass(frozen=True, slots=True)
class Filter:
    """What one connection may receive: a value, so the table is data a test can enumerate.

    ``sides`` holds the track sides the filter draws, ``all_sides`` marks an unfiltered picture,
    ``own_ids`` restricts a track to an explicit id set (``None`` means no id restriction) and
    ``weapons`` gates the transient layer.
    """

    sides: frozenset[str] = frozenset()
    all_sides: bool = False
    own_ids: frozenset[int] | None = None
    weapons: bool = False
    decision: str = MAP
    label: str = LABELS[MAP]
    #: the viewer's own side under a side-specific grant: the other side keeps its type, not its
    #: callsign, and every track is tagged friendly or hostile relative to this side
    side: str | None = None

    def allows_track(self, track: Mapping[str, Any]) -> bool:
        """Whether this track's payload may be sent: its id (when restricted) and then its side."""
        if self.own_ids is not None and track.get("id") not in self.own_ids:
            return False
        if self.all_sides:
            return True
        return _payload_side(track) in self.sides

    def allows_weapon(self, weapon: Mapping[str, Any]) -> bool:
        """Whether this weapon's payload may be sent.

        A weapon has no pilot, so its ``Color`` is all there is. A colour outside the three sides
        (a ``Violet`` projectile, an unknown export) names no coalition, so it is only sent on an
        unfiltered picture — under an allies-only or own-aircraft rule it is dropped, which is the
        direction that cannot leak.
        """
        if not self.weapons:
            return False
        if self.all_sides:
            return True
        side = _payload_side(weapon)
        if side in SIDES:
            return side in self.sides
        return False


def _payload_side(entry: Mapping[str, Any]) -> str:
    """The side a wire payload carries: its ``s`` field, else the side of its ``c`` colour."""
    side = entry.get("s")
    if isinstance(side, str) and side:
        return side.lower()
    return side_of(entry.get("c"))


def _everything(decision: str = ALL, label: str | None = None) -> Filter:
    return Filter(sides=ALL_SIDES, all_sides=True, own_ids=None, weapons=True,
                  decision=decision, label=label or LABELS.get(decision, LABELS[ALL]))


def _allies(side: str | None, decision: str = ALLIES) -> Filter:
    """Own coalition plus neutrals: enemy tracks and enemy weapons are absent.

    A side that is not a coalition draws nothing: an allies picture with no coalition to name is the
    empty picture, never the full one.
    """
    if side not in SLOT_SIDES:
        return _nothing()
    return Filter(sides=frozenset({side, "neutral"}), all_sides=False, own_ids=None,
                  weapons=True, decision=decision, label=LABELS[ALLIES])


def _own(viewer: Viewer) -> Filter:
    """The viewer's own aircraft, by id. An unknown own id answers nothing: it cannot guess."""
    return Filter(sides=frozenset({viewer.side}) if viewer.side else frozenset(),
                  all_sides=False, own_ids=frozenset(viewer.unit_ids), weapons=True,
                  decision=OWN, label=LABELS[OWN])


def _nothing(decision: str = MAP, label: str | None = None) -> Filter:
    return Filter(sides=frozenset(), all_sides=False, own_ids=frozenset(), weapons=False,
                  decision=decision, label=label or LABELS[MAP])


def filter_for(viewer: Viewer, view: MissionView | str, policy: Policy | None = None) -> Filter:
    """The one rule table: ``(viewer, mission view)`` -> the filter this connection receives.

    ``view`` is a ``MissionView`` or one of :data:`DECISIONS`; ``NONE_ENFORCED`` resolves through
    ``policy.f10_fallback`` first, so the table below only ever sees a decision it can draw.
    """
    policy = policy or Policy()
    decision = view.decision if isinstance(view, MissionView) else str(view)
    if decision not in DECISIONS:
        decision = MAP
    if decision == NONE_ENFORCED:
        decision = policy.f10_fallback
    if viewer.kind == GCI:
        return _grant(viewer, policy, decision)
    if viewer.slotted:
        return _slotted(viewer, view, decision)
    return _unslotted(policy, decision)


def _grant(viewer: Viewer, policy: Policy, decision: str) -> Filter:
    """The controller grant: a widening exception, so the mission's ceiling does not apply.

    ``viewers.gci.view: all`` widens to every track in every view. ``allies`` widens only as far as
    the grant holder's own coalition, and a grant holder with no side draws nothing.
    """
    if policy.gci_view == ALL:
        return replace(_everything(ALL, "All tracks (controller grant)"),
                       side=viewer.side if viewer.side in SLOT_SIDES else None)
    if viewer.side in SLOT_SIDES:
        return _allies(viewer.side)
    return _nothing()


def _public_side(side: str) -> Filter:
    """One coalition's picture for an unslotted viewer, from the operator's override."""
    return Filter(sides=frozenset({side, "neutral"}), all_sides=False, own_ids=None,
                  weapons=True, decision=ALL, label=PUBLIC_LABELS[side])


def _unslotted(policy: Policy, decision: str) -> Filter:
    """A viewer who is not in a slot — signed in or not — receives the same picture.

    The operator's ``viewers.unslotted`` override is the only rule here that widens past the
    mission's view: ``all`` / ``blue`` / ``red`` show that picture whatever the mission enforces.
    Under ``mission`` the mission's own view decides, and a viewer without a coalition can only be
    shown the all-tracks picture: ``All`` shows every track, any narrower view the map only.
    """
    if policy.unslotted == ALL:
        return _everything(ALL, PUBLIC_LABELS[ALL])
    if policy.unslotted in SLOT_SIDES:
        return _public_side(policy.unslotted)
    if decision == ALL:
        return _everything()
    return _nothing()


def _slotted(viewer: Viewer, view: MissionView | str, decision: str) -> Filter:
    """A viewer in a slot: the mission's ceiling, narrowed to the coalition the viewer sits on."""
    if decision == ALL:
        return _everything()
    if decision in (ALLIES, DEGRADED):
        return _allies(viewer.side)
    if decision == OWN:
        return _own(viewer)
    if decision == EXTENDED:
        option = pilot_decision(view) if isinstance(view, MissionView) else ALLIES
        if option == ALL:
            return _everything()
        if option == OWN:
            return _own(viewer)
        if option == ALLIES:
            return _allies(viewer.side)
        return _nothing()
    return _nothing()


# --------------------------------------------------------------------------- #
# Applying a filter to a frame


def _relative(track: Mapping[str, Any], side: str) -> dict[str, Any]:
    """One track as the holder of *side* may read it: tagged, and an enemy keeps its type only."""
    row = dict(track)
    own = _payload_side(row) == side
    row["fo"] = "friendly" if own else "hostile"
    if not own:
        for key in ("n", "g", "p"):
            row.pop(key, None)
    return row


def filter_frame(payload: Mapping[str, Any], rule: Filter, *,
                 known: set[int] | None = None) -> dict[str, Any]:
    """One built frame payload, cut to what *rule* may send.

    Every forbidden id leaves with its track — and a keyframe's ``t`` trail travels inside its
    track's payload, so a trail cannot survive its track — and every forbidden weapon leaves the
    ``w`` array. ``gone`` names ids by number only, so it is filtered against what this connection
    was actually sent: ``known`` is the connection's own set of delivered ids, pruned as they leave.
    Without it an unfiltered frame passes ``gone`` through and a filtered one sends nothing there,
    because an id it never delivered needs no removal.

    ``fog`` is added to the frame: the sentence the page prints about the rule in force.
    """
    frame = dict(payload)
    tracks = [track for track in payload.get("u") or [] if rule.allows_track(track)]
    weapons = [weapon for weapon in payload.get("w") or [] if rule.allows_weapon(weapon)]
    gone = list(payload.get("g") or [])
    if known is not None:
        leaves = [object_id for object_id in gone if object_id in known]
        known.difference_update(leaves)
        known.update(track.get("id") for track in tracks)
        known.update(weapon.get("id") for weapon in weapons)
    elif rule.all_sides and rule.own_ids is None:
        leaves = gone
    else:
        leaves = []
    if rule.side in SLOT_SIDES:
        tracks = [_relative(track, rule.side) for track in tracks]
    frame["u"] = tracks
    frame["w"] = weapons
    frame["g"] = leaves
    frame["fog"] = rule.label
    return frame
