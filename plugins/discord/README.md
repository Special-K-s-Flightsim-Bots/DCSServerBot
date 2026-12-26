# Plugin "Discord"
Add some helper commands to your Discord server.

## Configuration
As Discord is an optional plugin, you need to activate it in main.yaml first like so:
```yaml
# config/main.yaml
opt_plugins:
  - discord
```
You can configure the plugin with an optional `config\plugins\discord.yaml`:
```yaml
# config/plugins/discord.yaml
DEFAULT:
  ping_everyone:                # Handling of unauthorized @everyone or @here pings
    report: true                # create an audit report (default: true)
    timeout: 60                 # optional: timeout for 60 minutes (default: 60 minutes, 0 to disable)
    kick: false                 # optional: kick member on mentioning (default: false)
  on_join:                      # Auto-generate a welcome DM for a user (only works with privileged member intents)
    message: Welcome {name} to this server!
    mention: 9988776655443322   # Optional: Role id to mention (in addition to the user itself, if configured)
    channel: 1199228833774466   # -1 for DM, see also greeting_dm in bot.yaml!
  roles:                        # Auto-generate a message if a user gets or loses a specific role
    1122334455667788:           # role name or id
      on_add:
        message: '{mention}, welcome to the Sample role!'
        mention: '@here'                  # Optional: Role to mention (in addition to the user itself, if configured)
        channel: 9988776655443322         # -1 for DM
      on_remove:
        message: You lost the Sample role!
        channel: -1                       # -1 for DM
      on_leave:                           # on_leave will only work if you have the "Server Members Intent" privilege intent enabled
        message: '{name}, see you next time!'
        channel: -1                       # -1 for DM
  reaction:                               # Auto-generate a reaction message to give roles to people
    channel: 1122334455667788             # The channel id to hold the reaction message
    title: Welcome to {guild}!
    message: |
      Please react to give yourself a role!
    bot_trap: true                        # If true, a bot trap will be generated to auto-kick bot users that klick this role
    roles:
      '🇹':
        role: Tester                      # can be a role or id
        message: Test Role                # message to be displayed to users 
      '🇦': 
        role: 11223344556677
        message: Application Role
```

> [!IMPORTANT]
> You need to give DCSServerBot the following additional permissions:
> - Manage Roles (you need that for other plugins also already)
> - Time out members (if you enable timeout on everyone / here pings)
> - Kick, Approve and Reject Members (if you want to enable member kicking)

> [!NOTE]
> To have DCSServerBot give roles to users, you need to make sure that the bot's own role is above each of the roles
> it should give or take.
> 
> Also, DCSServerBot can _not_ detect an "@everyone" or here "@ping" if the user has the permission to do so.
> This means you need to secure your Discord server properly on your own.

## Discord Commands

| Command              | Parameter                                              | Channel | Role  | Description                                                                |
|----------------------|--------------------------------------------------------|---------|-------|----------------------------------------------------------------------------|
| /discord addrole             | member role                                            | all     | Admin | Allow DCS Admins to add roles to people that are below the bots role.      |
| /discord delrole             | member role                                            | all     | Admin | Allow DCS Admins to remove roles from people that are below the bots role. |
| /discord clear               | [channel] [older_than] [ignore] [after_id] [before_id] | all     | Admin | Purge a channel (default: current).                                        |
| /discord healthcheck |                                                        | all     | Admin | Checks your Discord server for potential security issues.                  |

> [!NOTE]
> You need to give DCSServerBot (temporary) admin permissions to run `/discord healthcheck`
