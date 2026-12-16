# Extension "Tacview"
Many servers run [Tacview](https://www.tacview.net/) to help people analyse their flight path, weapons employment and 
whatnot. It is an awesome tool for teaching and after action reports as well.<br/>
One of the downsides (besides a performance hit on servers) is, that you gather a lot of data and fill up your disk.
DCSServerBot takes care of both, it will a) warn you, if you configured Tacview in a way that is bad for your overall
server performance, and b) it can delete old Tacview files after a specific time. (see below)<br/>

## Configuration
To enable Tacview support, a change in nodes.yaml is needed:
```yaml
# config/nodes.yaml
MyNode:
  # [...]
  extensions:
    Tacview:
      installation: '%ProgramFiles(x86)%\Tacview'
      tacviewExportPath: '%USERPROFILE%\Documents\Tacview'
  # [...]
  instances:
    DCS.dcs_serverrelease:
      # [...]
      extensions:
        Tacview:
          autoupdate: true                      # if true, the bot will auto-update the tacview mod if the version of Tacview was updated on your server (default: false)
          show_passwords: false                 # hide passwords in your server status embed (default: true)
          host: 127.0.0.1                       # Tacview host (default)
          log: "%USERPROFILE%\\Saved Games\\DCS.dcs_serverrelease\\Logs\tacview.log" # Only needed, if you export tacview logs to a different file.
          tacviewRealTimeTelemetryPort: 42674   # default
          tacviewRealTimeTelemetryPassword: ''  # default
          tacviewRemoteControlPort: 42675       # default
          tacviewRemoteControlPassword: ''      # default
          tacviewPlaybackDelay: 600             # default 0, should be 600 for performance reasons
          tacviewDataCaptureMode: 8             # As of v1.9.5: default 1, defines at which frame Tacview should update (1 = every frame, 10 = every 10th frame). 
          alternate_recording: false            # let the bot record the flight itself (default: false)
          target: '<id:112233445566778899>'     # Optional: channel id or directory 
```
__Optional__ parameters (will change options.lua if necessary):</br>
* **tacviewExportPath** Sets this as the Tacview export path.
* **tacviewRealTimeTelemetryPort** Sets this as the Tacview realtime port.
* **tacviewRealTimeTelemetryPassword** Sets this as the Tacview realtime password.
* **tacviewRemoteControlPort** Sets this as the Tacview remote control port.
* **tacviewRemoteControlPassword** Sets this as the Tacview remote control password.
* **tacviewPlaybackDelay** Sets this as the Tacview playback delay.
* **delete_after** specifies the number of days after which old Tacview files will get deleted by the bot.
* **show_passwords** specifies whether to show the Tacview passwords in the server embed in your status channel or not.
* **alternate_recording** lets the bot record the flight itself through Tacview's real-time telemetry (see [Recording](#recording) below).
* **target** a channel or directory where your tacview files should be uploaded to on mission end.

### Recording
The bot can write the ACMI itself instead of reading the one DCS exports, in two ways:

* **alternate_recording: true** starts automatically. One recording is written per extension run: the bot connects when the DCS server reaches RUNNING and writes `Tacview-<timestamp>-DCS-Host-<mission>.acmi` into **tacviewExportPath** while the mission runs; the file is closed when the server shuts down. It is independent of **target**: with both set, the live recording is written and DCS's own exported file is still copied or uploaded when the mission ends.
* `/tacview record_start [filename]` and `/tacview record_stop` start and stop one on a running server. Without a name the file is `recording-Tacview-<timestamp>-<mission>.acmi`; `record_stop` answers with the file written and uploads it to **target** if one is configured.

Both need real-time telemetry to be enabled and reachable — **tacviewRealTimeTelemetryEnabled**, **tacviewRealTimeTelemetryPort** and **tacviewRealTimeTelemetryPassword**.

To delete old tacview files, check out the [Cleanup](../../services/cleanup/README.md) service.

> [!NOTE]
> The tacviewDataCaptureMode parameter can take any value, but these are the recommended ones by the Tacview team:
> 1 = accurate
> 8 = balanced
> 16 = fast

> [!TIP]
> You can rename the Tacview extension in your server status embed by setting a "name" in the configuration like so:
> ```yaml
> extension:
>   Tacview:
>     name: MyFancyName  # Optional: default is "Tacview"
> ```

> [!IMPORTANT]
> Autoupdate with Tacview works differently from autoupdate with many other solutions.
> The bot cannot autoupdate Tacview itself; all it can do is to update the instances whenever you updated the Tacview
> version on your server.
