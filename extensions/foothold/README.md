# Extension "Foothold"

Updates a selected Foothold mission to the latest published release when the mission is loaded.

## Configuration

In the web console, open **Nodes**, select the node and open the **Instance** tab for
the server. Under **Extensions**, select **+ Add → Foothold**, then switch the new card
to **Enabled**. Repeat for each instance that should update automatically. The Foothold
plugin under **Plugins & Services** provides the web manager separately.

You can also configure the instance in `config/nodes.yaml`.

```yaml
# config/nodes.yaml
MyNode:
  instances:
    DCS.dcs_server1:
      extensions:
        Foothold:
          enabled: true
```

## Automatic updates

When the bot loads a mission with extensions enabled, Foothold checks the selected mission's
embedded Config stamps against the latest published release. Publishing a release does not
interrupt a running mission. A successful update creates a new `.miz` beside the original
and moves its rotation slot to the new file. The original and external Config stay in place.

* **Verified updates.** When the release includes `foothold-mission-updates.json`, the extension
  uses the web manager's update rules and downloads both map archives to verify the changes.
  Compatible local edits, including briefings, weather, mission options and extra `DTC/*.dtc`
  files, stay in the copy. A custom name keeps its own versioned filename, so day and night
  missions remain separate.
* **Review required.** If the manifest has no matching update, verification fails or the new
  filename or its bot backup already exists, the extension keeps the selected mission.
  Check the node log for details. The bot also sends a warning to the audit log when available.
  Review the mission in the Foothold manager before choosing a full download.
* **Older releases without this manifest.** The extension still uses an exact
  `foothold-files.json` match when available. Otherwise it selects the full release mission,
  which can omit local customizations.

The update is skipped, and the selected mission loads unchanged, when the mission is not a
Foothold mission, is already on the latest release or newer, has no matching release asset for its
map and Config variant, or when the download or write fails.

The extension is hidden from server status embeds. It runs on the master or agent node
that owns the mission files.
