# Radar fog fixtures: three `optionsView` missions

Three tiny `.miz` archives, each a valid zip with the three members `MizFile` opens (`mission`,
`options`, `warehouses`). They exist so the fog-of-war rules read a **real-shaped** mission table
instead of a dictionary a test invented.

## Provenance

All three were derived from ONE real mission on the build box:

```
<Saved Games>/DCS.openbeta_server/Missions/Operation_Clear_Field.miz
```

The `forcedOptions` table, the `difficulty` table and the `weather` block are that file's own values,
trimmed to the keys the fixtures need; a real `mission` member carries hundreds of keys (triggers,
warehouses, unit tables) and none of them matter here. Mission names, dates and start times are
replaced with a fixed neutral value, so no file name, callsign or unit name from the source survives.

That source file states two different views, which is exactly the ambiguity the property exists for:
`mission.forcedOptions.optionsView = "optview_allies"` while
`options.difficulty.optionsView = "optview_all"`.

## What each fixture pins

| fixture | `mission.forcedOptions.optionsView` | `options.difficulty.optionsView` | pins |
|---|---|---|---|
| `optview_all.miz` | `optview_all` | `optview_onlymap` | `forcedOptions` wins: the read answers `optview_all`, not `optview_onlymap` |
| `optview_myaircraft.miz` | *absent* | `optview_myaircraft` | the `options` member is read when the mission enforces no view |
| `optview_extended.miz` | `optview_extended` | `optview_all` | the six-row `optionsViewExtended` table, in editor role order (pilot, JTAC, tactical commander, observer, spectator, airboss) |

`optview_extended.miz` carries 15-entry `visibleUnitLayersMask` maps per row with the pilot's entry
fully visible and index 7 of the **spectator** row `false`. Only the pilot row is interpreted, so
that hidden layer does not degrade the mission; the degrade case (a `false` in the **pilot** row) is
built in the test itself, because DCS writes that table from the editor and a hand-edited fixture
would be the only copy of the shape.

The `visibleUnitLayersMask` indices are undocumented in DCS: the fixtures record which layers a
mission shows, never what a layer means.
