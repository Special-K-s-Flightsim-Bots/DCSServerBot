# Extension "LotAtc"
Another famous extension for DCS is [LotAtc](https://www.lotatc.com/) by D'Art. If you think about any kind of proper
GCI or ATC work, there is no way around it. It perfectly integrates with DCS and DCS-SRS.<br/>
You'll get a notification in your server status embed about ports and - if you like - passwords and the version of 
LotAtc printed in the footer. If a GCI gets active on your server, players of the respective coalition will be informed
via the in-game chat and a popup. Same if the GCI leaves their slot again.

> [!IMPORTANT]
> LotAtc > 2.5+ uses Qt6, which is not compatible with Windows Server 2016 anymore.
> You might encounter an error like "Entry Point Not Found" for SetThreadDescription in Qt6Core.dll. 
> This is because Windows Server 2016 lacks some DLL support required by Qt6.
> To work around this, you can either update your operating system (recommended) or you download the zip file
> at https://www.lotatc.com/download/packages/qtwin2016_270.zip and unpack it into your Mods/services/LotAtc/bin
> directory.

> [!NOTE]
> LotAtc 3 is installed as a separate application next to LotAtc 2. If you run LotAtc 3, set the node's
> `installation` to the LotAtc 3 directory (`%ProgramFiles%\LotAtc3` by default, not `%ProgramFiles%\LotAtc`),
> because both versions have their own install folder and their own updater. While LotAtc 3 is in its beta
> phase, set `beta: true` on the node to allow beta and release-candidate versions (e.g. `3.0.0.201`) to be
> installed; leave it off to stay on the stable 2.x line. Once a stable 3.0 release is out, `beta: false`
> still picks it up on a LotAtc 3 installation.

## Configuration
```yaml
# config/nodes.yaml
MyNode:
  # [...]
  extensions:
    LotAtc:
      installation: '%ProgramFiles%\LotAtc' # the installation path to your LotAtc installation (%ProgramFiles%\LotAtc3 for LotAtc 3)
      beta: false                           # allow beta and release-candidate versions of LotAtc on this node (default: false)
      autoupdate: true                      # auto update LotAtc, if a new version is available online (default: false)
      announce:             # Optional: post a message to Discord after every update
        title: LotAtc has been updated to version {}!
        description: 'The following servers will be updated on the next restart:'
        footer: Please make sure you update your LotAtc client also!
        mention:            # Optional mentioning
          - DCS
  instances:
    DCS.dcs_serverrelease:
      # [...]
      extensions:
        LotAtc:
          autoupdate: true          # auto update LotAtc in this instance, if a new version is available (default: false)
          show_passwords: false     # show passwords in the server status embed (default = true)
          host: "myfancyhost.com"   # Optional: Show a different hostname instead of your servers external IP
          port: 10310               # Optional: your LotAtc port (default: 10310)
          use_jsonserver: true      # Optional: enable LotAtc Link
          jsonserver_port: 8081     # Optional: you can specify any parameter from LotAtc's config.lua in here to overwrite it
          # ...
```

> [!TIP]
> You can rename the LotAtc extension in your server status embed by setting a "name" in the configuration like so:
> ```yaml
> extension:
>   LotAtc:
>     name: MyFancyName  # Optional: default is "LotAtc"
> ```
