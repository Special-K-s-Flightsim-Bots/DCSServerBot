# Tacview Service
The Tacview service indexes the Tacview recordings of every instance on a node into the database, so
the replays page can list them. It runs on every node, master and agent alike, and it scans whether
the instance is running or not.

## Configuration
The configuration is held in `config/services/tacview.yaml`. The service is active on a node as soon
as that file exists; without it nothing is scanned. The `index` block of an instance switches the
scan on for that instance:

```yaml
# config/services/tacview.yaml
DEFAULT:
  index:                                  # Scan every instance of this node.
    minutes: 5                            # Minutes between two scans (default: 5).
DCS.dcs_serverrelease:
  dcs-01:                                 # Instance name, as in nodes.yaml.
    index:                                # This block can be left empty for the default interval.
      minutes: 15
```

The scanned directory is the Tacview extension's `tacviewExportPath` — the instance's own value,
then the node's, then the installation default. An instance carrying `index` but no export directory
resolves nothing and is skipped.

Several instances may name the same directory: it is scanned once per pass, with the shortest of
their intervals, and its rows carry no `server_name` because no single instance owns them. A
directory named by exactly one instance keeps that instance's name on every row.

The tables (`tacview_recordings`, `tacview_aircraft`) belong to the Tacview plugin, which creates
them through its migration. The service only reads and writes them, and logs once when they are
missing instead of creating them.

## Pilot names and UCIDs
Every aircraft row carries the pilot name the ACMI writes and, beside it, `player_ucid`: the player
that name belonged to at the recording's own `ReferenceTime`. `players_hist` keeps the OLD name with
`time = last_seen`, so the name in force at T is the earliest history row of a UCID at or after T;
a UCID with no such row is still on `players`. One statement per recording resolves all of its
distinct names. A name no row carries, or a nick two UCIDs carried, leaves `player_ucid` empty — a
wrong UCID is worse than none — and the recorded name always stays.

A recording the index already holds with empty UCIDs is re-resolved from its stored pilot names in
the same pass, without reading the file again. A database whose `tacview_aircraft` has no
`player_ucid` column yet (an agent whose migration has not run) is indexed without UCIDs after one
warning.

`players` and `players_hist` belong to the mission plugin. An installation without it carries
neither table, so the pass probes for both once and resolves nothing there: the recordings still
index, every `player_ucid` stays empty, and one info line names the reason.