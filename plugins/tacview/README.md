# Plugin "Tacview"
[Tacview](https://www.tacview.net/) is a famous flight analysis tool for DCS World.<br>
DCSServerBot supports it as an [extension](../../extensions/tacview/README.md), to manage and display the 
configuration in your servers and a plugin, to install or uninstall Tacview in/from your servers. 

## Configuration
As Tacview is an optional plugin, you need to activate it in main.yaml first like so:
```yaml
# config/main.yaml
opt_plugins:
  - tacview
```

Optionally, you can configure a directory to upload the Tacview files into on `/tacview download` in a file named
config\plugins\tacview.yaml:
```yaml
# config/plugins/tacview.yaml
DEFAULT:
  upload:
    channel: 1122334455667788  # Discord channel ID to upload Tacview files to, use -1 for DMs
```

## Replay index
The replay index is not part of this plugin: the Tacview service scans each instance's
export directory into the database, and it runs on every node, so agent instances are indexed too.
One row per recording and one row per aircraft, ready for the web page. Files that did not change
are not re-read, rows of files that disappeared are deleted. A pass only retires rows of its own
export directory, so several instances on one node keep their own recordings; a directory shared by
two instances stays one set of rows, with no server name.
```yaml
# config/services/tacview.yaml
DEFAULT:
  index:
    minutes: 5
```

Each aircraft row keeps the pilot name the ACMI carries and, beside it, the UCID that name resolved
to at the recording's own `ReferenceTime` — so a player who renamed later stays attached to their old
recordings. A name no table knows, or a nick two UCIDs carried, is stored with an empty `player_ucid`
and the name untouched. An installation without the mission plugin has no `players`/`players_hist`
to ask: the index still runs there and leaves the UCID empty.

Configuration, enablement and the interval live in the service: see
[services/tacview/README.md](../../services/tacview/README.md). The tables stay plugin-owned
(`plugins/tacview/db/tables.sql`): the plugin creates them through its migration, the service only
consumes them and logs once when they are missing.

Any additional configuration is handled in the [extension](../../extensions/tacview/README.md).

## Discord Commands
The following Discord commands are available through the LotAtc plugin:

| Command               | Parameter     | Channel | Role      | Description                                                                                                    |
|:----------------------|:--------------|:--------|:----------|:---------------------------------------------------------------------------------------------------------------|
| /tacview download     | server file   | all     | DCS       | Download a server or player Tacview file.                                                                      |
| /tacview record_start | server [file] | all     | DCS Admin | Start a temporary Tacview recording.                                                                           |
| /tacview record_stop  | server        | all     | DCS Admin | Stop the temporary Tacview recording. If a target is specified, the file will be uploaded.                     |

> [!IMPORTANT]
> You need to install the Tacview extension with `/extension install <Tacview>` to use this plugin.
