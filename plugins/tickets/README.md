# Plugin Tickets
A ticket desk for the DCS World servers: a member files a ticket from the website, staff answer and
close it, and the closed conversation stays readable afterwards. The Discord half is optional and off
by default — the desk works with no Discord channel at all.

## Configuration
As Tickets is an optional plugin, you need to activate it in main.yaml first:
```yaml
# config/main.yaml
opt_plugins:
  - tickets
```

The plugin is configured with a file named config/plugins/tickets.yaml. It boots with **no config file
at all** — the shipped type list applies and the Discord half stays off. A sample lives in
`samples/plugins/tickets.yaml`:
```yaml
# config/plugins/tickets.yaml
DEFAULT:
  types:                        # The kinds of ticket the desk offers. `id` is stored on the ticket.
  - id: bug
    label: Bug report
    help: Something is broken or behaves wrong.
  - id: ban
    label: Unban request
    help: Please attach the ban reason and the date.
    banned_only: true           # Offered only to a reporter whose linked player is banned.
  - id: other
    label: Other
    help: An account problem, a question, or anything that is not one of the two above.
  limits:                       # The length bounds of a ticket's two text fields, in characters.
    subject: 120
    body: 4000
  retention_days: 0             # How long a closed ticket is kept, in days (0 keeps it for ever).
  auto_close:                   # Closing a ticket that has gone quiet, without anybody pressing Close.
    enabled: false              # Off: a ticket waits for ever.
    after_days: 7               # How long a ticket may stay quiet before it closes, in days.
    warn_days: 2                # Warn the thread this many days before the close (0 = no warning).
  attachments:                  # The files a ticket carries: one folder per ticket under `dir`.
    dir: config/tickets/attachments
    max_file_mb: 25             # How large a single attachment may be, in MB (1-100).
    max_files: 10               # How many files one ticket may hold at once (1-50).
  discord:                      # The optional Discord half. Leave it off if you already run a ticket bot.
    enabled: false
    panel_channel: -1           # The channel the ticket panel is posted in (-1 disables the panel).
    category: -1                # The category a ticket's own channel is created in (-1 = top level).
    access_roles: ["Admin", "DCS Admin"]
    ping: ""                    # An extra role mentioned when a ticket is opened.
```
Every key is described in the **Configuration reference** on the documentation site, which is
generated from the plugin's schema. A key the schema does not know is refused, so that reference is
the complete list of settings.

A type that declares `banned_only: true` is offered to a reporter the roster links to a player only
while that player holds an active ban, and always to a reporter nobody can link to a player — an
appeal that cannot be reached is the worse failure. The type stays configured either way: a ticket
already filed under it keeps its own name in the reporter's list and thread, and only the picker is
narrowed.

## Filing a ticket
A ticket is filed from one of two doors, and every door writes the same ticket:

* **The website** — the reporter's own door. A signed-in visitor opens the site's **Support** page
  (`<site>/tickets`), picks one of the configured types, and writes a subject and a message. The page
  then lists their own tickets — open and closed — and one thread lives at `<site>/tickets/<id>`. The
  Support entry is opt-in: a site shows it once its `nav` list names `tickets`.
* **Discord** (optional) — when the half is on, the bot posts a panel in the configured
  `panel_channel` (`/ticket panel` refreshes it), and a press on it files the ticket. What the press
  does next depends on what the bot can READ and whether a ticket can be LINKED:

  | mode | when | the filing |
  | --- | --- | --- |
  | `channel` | the bot holds the `message_content` intent | a private channel `tk-<id>-<type>` for the reporter and the staff; everything typed in it lands in the same ticket, marked *by Discord* |
  | `link` | no such intent, and a link can be built | no channel at all: the ticket lives on the site, the reporter is mailed its address, and the bot's admin channel (`channels.admin`) is pinged with the same link |
  | `off` | no such intent, and a link cannot be built | the panel is not offered, and `/ticket panel` answers what is missing (`auth.public_base_url`, or a site whose `nav` names `tickets`) |

  Without `message_content` Discord blanks the text of every message the bot did not send, in the
  gateway and in the REST answers alike, so a channel would be a room nobody can read — which is why
  a link-mode install hosts no ticket channel at all.

The console (`/tickets`) is the staff queue, not a third filing door: it lists the tickets a signed-in
staff member may see and opens one at `/tickets/<id>`.

## Who sees what
A ticket is filed into a **queue**, and the queue is one of the `managed_by` values your servers
declare in servers.yaml. A ticket filed on a site whose group role is `5th Guards` lands in the
`5th Guards` queue; a site that declares no such role files into the untagged bucket.

* **Admin** sees every queue;
* **DCS Admin** sees the queues its own `managed_by` roles name, plus the untagged bucket;
* a **manager** sees the queues it holds and nothing else.

A reporter sees only their own tickets, on the website, and never a queue. A ticket that is not
yours answers the same "Ticket not found." a missing id does, so an id cannot be probed.

Reporter identity, name and UCID are **snapshots**: removing a player from the roster or deleting a
site never rewrites or deletes a conversation. A `managed_by` change is an access change — tickets
filed under the old value become visible to whoever holds the new one.

## The state of a ticket
A ticket is always in exactly one of three states, and only a write moves it:

| state | how it gets there | what it means |
|---|---|---|
| `open` | a ticket is filed | nobody has answered yet |
| `accepted` | the FIRST message a staff member writes in the ticket's scope — a console reply, a Discord reply or a hidden note | a staff member has taken the ticket |
| `closed` | a staff member closes it | done; the transcript is frozen |

The accept is automatic and needs no button: the message insert and the accept are one transaction,
stamped with the answering member's name. A second staff message does not move it (the update is
conditional on the ticket still being `open`), a reporter's own message never accepts, and a closed
ticket is never accepted. The staff badge counts every ticket that is not closed, so a ticket does not
go quiet the moment somebody picks it up.

The reporter has a badge of their own on the site: the number of their OWN tickets holding a staff
answer newer than their last look. It reads the same seen marker the staff badge reads, so opening a
ticket clears both.

## Notifications
Two direct messages are sent, and only while the Discord half is on:

* the reporter is told their ticket has a **new answer** — every VISIBLE staff reply sends one, a
  hidden note and a reporter's own message send none. A reporter with no Discord id (a local account)
  gets nothing, which is what their site badge is for;
* the member a ticket is **handed to** is told it is theirs.

The message carries the ticket's address on the site it was filed from, built from that site's own
`slug` and the installation's `auth.public_base_url` (`services/webservice.yaml`) — no host is ever
hard-coded. A ticket that named no site, a site the catalogue no longer carries and an installation
with no public origin all send the message without a link. A message that cannot be delivered
(closed direct messages, a member Discord does not know) is one warning: the ticket is written either
way.

## Files on a ticket
A reporter and the staff may attach files to a ticket — to the opening message and to any reply. The
bytes are kept on disk under `attachments.dir`, one folder per ticket, under a name the plugin
generates; the original file name is only ever stored in the database and used for the download. The
accepted types are a closed list — `.acmi .zip .png .jpg .jpeg .webp .txt .log` — and the caps are
`attachments.max_file_mb` per file and `attachments.max_files` per ticket. A file the plugin refuses
takes the whole call down with the file named: no ticket is ever filed with an attachment silently
dropped. The directory must be writable by the bot and is NOT served by any web server.

## Closing a ticket
Closing is staff-only. It freezes one **transcript** (the ticket plus its whole thread, hidden notes
included) inside the same transaction that sets the closing timestamp, so two staff pressing Close at
once produce one closed ticket and one record; the second is a typed refusal. After that, the reporter
can still read their own conversation at `/tickets/<id>` for as long as the row exists. With the
Discord half on, the ticket's channel is deleted once the record is frozen.

Closing also **wipes the files**: their rows are stamped as wiped inside the close, and the bytes are
deleted once it has committed. The transcript keeps every file's NAME and size, marked as removed
when the ticket was closed — the conversation still says what was sent, without keeping the bytes.

## A ticket that goes quiet
The desk can close a ticket nobody answers, and purge the ones it is done with, without anybody
pressing a button. Both rules live in the plugin's own hourly sweep, so a headless install does the
same work as one with a Discord half. Both are off by default.

`auto_close` closes a ticket by SILENCE — the quiet time is measured from the last message **somebody
wrote** in the thread (the reporter or a member of staff), or from the moment the ticket was opened
when nobody has written in it. The desk's own `system` lines (a forward's notice, the warning itself)
are not somebody answering and do not postpone the deadline. Only `open` and `accepted` tickets are
candidates: a closed one is never touched, and a ticket nobody ever answered closes like any other.

With `warn_days` above 0, the thread is told ONCE, `warn_days` before the close:

> This ticket closes itself in 2 day(s) unless somebody answers.

The warning is a visible `system` message, so the reporter reads it on the site, in the console and in
the ticket's Discord channel. An answer AFTER the warning ends that silence, and the next silence is
warned again. When the quiet time runs out, the ticket is closed through the ordinary close: the row
lock, the frozen transcript, the wiped files and the deleted Discord channel are all the same code a
staff member's Close takes. The closing words name the silence — *Closed automatically after 7 day(s)
without an answer.* — `closed_by` is `auto:silence` (a constant, never a member's name) and the audit
entry names the ticket and the number of days. No direct message is sent: the warning was the notice.

`retention_days` is how long a CLOSED ticket is kept, measured from its close. A ticket past its
window is deleted with its whole thread, its views and its file rows, and its bytes are removed from
the disk. The audit entry is what remains of it:

> purged ticket #12 (closed 2026-11-02 08:14:00, kept 30 days) - its thread, its files and its views
> are gone

`0` keeps everything for ever, which is what every install does until an operator states a window.

Both rules work a bounded batch per run (50 tickets each) and handle every ticket in its own
transaction: a ticket that cannot be closed or purged — a locked row, a file that will not unlink — is
one warning naming that ticket, and the sweep carries on. A ticket is never warned and closed in the
same run, and a warning is written at most once per silence.

## Hidden notes
Staff can add a **hidden note** to a thread from the console. A reporter never receives one — neither
on an open ticket nor in the transcript of a closed one. A note lives on the website and in the
console only: a Discord channel has no half-audience, so a hidden note is never written there and a
console note is not mirrored into the channel.

## Files
| file | what it holds |
|---|---|
| `actions.py` | the eleven actions every surface calls by qualname (seven reads, four writes), and the sweep the cog runs on its own |
| `policy.py` | the ONE scope and staff decision, plus the queue list open_ticket validates against |
| `types.py` | the config type list — one reader, validated once, fail-closed |
| `reads.py` / `writes.py` | every SELECT, and every INSERT/UPDATE (one transaction each) |
| `transcript.py` | the frozen snapshot and the one audience filter both retrieval paths use |
| `files.py` | the attachment store: the one name validator, writer and reader of the bytes on disk |
| `gate.py` | which running cog holds the config, and whether the Discord half is on |
| `db/tables.sql` | `tk_tickets`, `tk_ticket_messages`, `tk_ticket_attachments`, `tk_ticket_views`, `tk_panels` |

The `tk_` prefix is required: `plugins/tournament` already owns `tm_tickets` (entry tickets for a
competition).
