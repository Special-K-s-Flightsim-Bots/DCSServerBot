# Extension "Foothold"

Updates a selected Foothold mission to the latest published release when the mission is loaded.

## Configuration

Add the extension to an instance in your `nodes.yaml`:

```yaml
# config/nodes.yaml
MyNode:
  instances:
    DCS.dcs_server1:
      extensions:
        Foothold:
          enabled: true
```

The extension is hidden from server status embeds. When enabled, every mission load checks the
selected mission's embedded Foothold Config stamps. A mission whose release is older than the
latest published release is downloaded as a new `.miz` beside the selected mission, and the
mission-list slot moves to the new file. The old mission file is left untouched. If the latest
release carries a matching `foothold-files.json` source for the selected mission, the smaller
files-only copy is built instead of the full mission archive.

The update is skipped, and the selected mission loads unchanged, when the mission is not a
Foothold mission, is already on the latest release or newer, has no matching release asset for its
map and Config variant, or when the download or write fails.

The extension runs in the node process that owns the mission files and reads and writes them from
the local filesystem, so it works on master and agent nodes alike.
