# Firewall Service
This service controls the Windows Firewall for your DCS servers and all registered applications.
It also generates information about your network usage and has DDoS detection.

If you do not have a static IP address, you can use this service to auto-restart your servers on IP changes.

## Configuration
The (optional) configuration file for this service has to be placed into config\services\firewall.yaml:
```yaml
# config/services/firewall.yaml
DEFAULT:
  manage_rules: true                # Set to false if you want to manage your own firewall rules
  ddos_detection:                   # Optional DDoS-check
    enabled: true                   # enable DDoS detection (default: false)
    action: alert                   # "alert" = detect+notify only, "block" = alert + firewall block (default: alert)
    threshold_sigma: 3.0            # z-score threshold for anomaly detection (default: 3.0)
    min_samples: 30                 # minimum baseline samples before detection starts (default: 30)
    min_abs_recv_mbps: 10           # minimum node-wide inbound bandwidth in MB/s before a node attack is considered (default: 10)
    consecutive_ticks: 3            # consecutive anomaly ticks to confirm DDoS START (default: 3)
    recovery_ticks: 5               # consecutive normal ticks to confirm DDoS END (default: 5)
    alert_cooldown_minutes: 15      # minimum minutes between repeated alerts (default: 15)
    baseline_lookback_minutes: 30   # minutes of historical data to seed baselines on startup (default: 30)
    udp_sniff_duration: 10          # seconds to sniff UDP for non-player source IPs (default: 10)
    udp_sniff_iface: null           # network interface for UDP sniff, null = auto-detect (default: null)
    bandwidth_interfaces: []        # adapters the node-wide bandwidth signal reads; empty resolves the adapter behind the egress route (default: [])
    whitelist: []                   # static IPs always allowed during blocks (e.g. admin IPs) (default: [])
    max_conns_per_ip: 3             # auto-block IPs with more TCP connections on a port, 0=disable (default: 3)
    min_excess_conns: 10            # minimum excess TCP connections to trigger an anomaly (default: 10)
    min_non_player_ips: 10          # minimum non-player UDP source IPs to trigger an anomaly (default: 10)
    min_abs_bytes_per_sec: 4194304  # optional: ONE global byte floor that overrides every port kind; leave it out to use the kind defaults (game/extension: 4194304, web: 8388608)
    port_overrides: {}              # per-port threshold overrides keyed by port number; the escape hatch for one port (default: {})
```

### DDoS Detection Configuration (ddos_detection)
To enable DDoS detection, first you need to install the [NPCAP](https://npcap.com/#download) library on Windows.
This is necessary to sniff UDP traffic.

After that, specify a `ddos_detection` block in your firewall.yaml and set `enabled: true`.
You then get a lot of options to configure the detection. Most users will not need to change anything else.

#### Detection signals
Every port the product owns feeds a byte series and is checked for a byte-rate anomaly. The connection-based checks run on game ports only.
A port is labelled by its owner: a DCS instance by its server name, its webgui port as `<server>:webgui`, its extension ports as
`<server>:extension`, and a service's port as `service:<name>`.

1. **Per-port inbound byte rate** — the primary signal, on every port kind. The rate is the bytes moved on the port since the previous
   tick, divided by the measured time between the two ticks, so a delayed or backlogged monitoring loop does not inflate it. The signal is
   anomalous when the rate clears `max(min_abs_bytes_per_sec, 2.0 x the port's learned mean)` **and** its z-score is above `threshold_sigma`.
   The absolute floor is a floor, not the decision: a fixed rate alone never calls a busy port an attack, and the relative term catches a
   small port's genuine multiple. The START alert names the floor that applied, the term that set it, and the `2.0x` multiple.
2. **Excess TCP connections** (game ports) — the port's total TCP connections minus the connected players. Each player holds exactly one
   TCP connection; everything above that is excess (ED server-list probes, port scanners, attack bots).
3. **Non-player UDP source IPs** (game ports) — the unique source IPs that send UDP to the port and are not in the set of TCP player IPs.
4. **Per-IP TCP connection count** (game ports) — a single IP that holds more than `max_conns_per_ip` TCP connections to a port. Such an
   IP is auto-blocked in `block` mode and only reported in `alert` mode (see below).
5. **Node-wide inbound bandwidth** — the inbound byte rate over the adapters the signal reads (see below). It catches an attack that
   saturates the network link even when the per-port statistics look normal. This signal only notifies; it never blocks a server.

#### Thresholds
Each threshold resolves in this order: a `port_overrides` entry for the port, then the global `ddos_detection` setting, then the default
for the port kind, then the built-in fallback.

For `min_abs_bytes_per_sec` that order means: a global value overrides every port kind (so a single global figure replaces both the
4 MB/s game/extension default and the 8 MB/s web default); a `port_overrides` entry wins over both the global value and the kind default,
which makes it the escape hatch for one port; and with neither set, the kind default applies — 4 MB/s for game and extension ports,
8 MB/s for web ports.

For every threshold, this absolute setting only sets the floor. The per-port byte signal still needs `2.0 x` its learned mean and a
z-score above `threshold_sigma` on top of it.

#### State machine per signal
```
NORMAL → (consecutive_ticks anomalous ticks) → DDoS START
       → (periodic updates every alert_cooldown_minutes while the attack continues)
       → (recovery_ticks normal ticks) → DDoS END → NORMAL
```

#### Baseline behavior
* Welford's online algorithm — the running mean and variance adapt continuously; there is no fixed window.
* Only non-anomalous ticks update the baseline, so attack data cannot contaminate it.
* On startup, recent `port_traffic` rows seed the baselines (`baseline_lookback_minutes`).
* A level that stays anomalous for 15 ticks without a firewall block guarding it is folded into the baseline as the new normal: the
  centre moves to the run's mean while its spread stays. The fold writes one INFO line, e.g.
  `DDoS baseline migrated for <label>: mean <old> -> <new> after 15 sustained anomalous ticks with no block applied`.
  A signal a block guards never migrates — folding it would teach the baseline to accept an attack.
* The cleanup task removes `port_traffic` rows older than one month.

#### Node-wide bandwidth (alert only)
The signal reads the adapters named by `bandwidth_interfaces`. With the list empty or absent it resolves the single adapter that carries
the egress route, found by its address rather than by its name. A configured name the node does not have disables the signal and names the
adapters that do exist in one warning.

The signal divides the bytes moved between two ticks by the measured time between them. A reading is anomalous only when it is above the
effective floor **and** its z-score is above `threshold_sigma`. The effective floor is the highest of: `min_abs_recv_mbps`, twice the
baseline mean, and the baseline mean plus `threshold_sigma` standard deviations.

This signal only notifies. It never blocks a server, and a manual `/ddos block node` is undone by `/ddos unblock`, not by a recovery of
the bandwidth.

#### Automatic per-IP blocking (max_conns_per_ip)
With `action: block` and `max_conns_per_ip` greater than 0, an IP that holds more TCP connections than that to a game port is blocked through the
firewall helper. The block is written to the single persistent Windows Firewall rule `DCS-blocked`, which accumulates every blocked IP and is
removed only when the last IP is lifted. The rule is not tied to DCS.exe or to specific ports — it blocks all traffic from the listed IPs.

The count is per IP address, not per player: several players behind one NAT address each hold a connection, so a site behind one address can
reach the limit without an attacker behind it. Watch `/ddos blocked` when players share an address, and raise `max_conns_per_ip` above the
number of players that site runs.

With `action: alert` nothing is written: the address is named once per run above the limit in one WARNING carrying the IP, its connection
count and the limit, and the check runs no firewall command.

An automatic block has a lifetime of 24 hours. It is lifted automatically through the helper when it expires, or by hand with
`/ddos blocked`.

#### Extension ports during a block (action=block)
A game-port block covers the server's public extension ports too: each of them gets the same block rule as the game port and reuses the game
port's player IP list, so the players already connected to the game port keep their access on the extension ports as well.

#### Dynamic whitelist (action=block)
When `action` is set to `block`, the service tails the DCS log (`dcs.log`) during a UDP DDoS block.
Any player that connects via TCP during the block is added to a dynamic whitelist, and the firewall rule is refreshed to allow that
player's IP on UDP. This ensures legitimate players can join even while the UDP port is under attack.

The log tail stops automatically when the DCS server is shut down (status is not RUNNING or PAUSED).

#### Retired key: node_block
`ddos_detection.node_block` is retired. The node-wide bandwidth signal now only notifies and never blocks a server, so the key no longer
changes any behaviour. A firewall.yaml that still carries the key keeps loading, the log names it once, and the next save writes the
config without it.

## Commands
`/ddos` is a command group:

| Command | Access | Purpose |
| --- | --- | --- |
| `/ddos status` | DCS Admin | Show DDoS detection status and statistics |
| `/ddos block` | Admin | Manually activate DDoS blocking for a server or the whole node |
| `/ddos unblock` | Admin | Deactivate a manual DDoS block for a server or the node |
| `/ddos blocked` | Admin | List the automatic per-IP blocks with the age of each block, or lift one behind a confirmation prompt |
| `/ddos baseline reset` | DCS Admin | Clear a learned baseline: `all`, one `server`, or the `node` bandwidth series |
| `/ddos pause` | DCS Admin | Pause detection for a scope (`node`, `port`, `all`) |
| `/ddos resume` | DCS Admin | Resume detection for a scope |
| `/ddos whitelist add` / `remove` | DCS Admin | Add or remove an IP that is always allowed through during blocks |
| `/ddos blacklist add` / `remove` | DCS Admin | Permanently block or unblock an IP in the `DCS-blocked` rule |
| `/ddos test start` / `stop` | Admin | Simulate a DDoS attack for testing |
