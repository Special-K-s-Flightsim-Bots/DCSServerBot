"""The desk's two direct messages, and the reporter's own unread count.

Pinned here, against the same stateful double ``tests/test_tickets_actions.py`` drives:

* a STAFF answer to a ticket that was filed on a site sends the reporter ONE direct message naming
  the ticket and linking it on the site it came from — the link is the site block's own slug in
  front of the installation's own configured origin, and no origin means the sentence alone plus one
  WARNING naming the key;
* a staff answer to a ticket filed in DISCORD or on the CONSOLE sends NOTHING: those conversations
  live in their own channel / their own page;
* a hidden staff note, a reporter's own reply, a reporter with no Discord id and an installation
  with the Discord half switched off send NOTHING — and the write lands either way;
* a forward sends the NEW responsible member one message, and only a ``discord:`` identity has a
  recipient at all;
* a ticket whose site has left the catalogue, and an installation with no public origin, still send
  the sentence — without a link;
* an undeliverable message (closed DMs, an unknown user) is ONE WARNING and never a failed or rolled
  back write;
* ``ticket_unread_mine`` answers how many of the CALLER'S OWN tickets hold a staff answer newer than
  their last look, from the SAME seen marker the staff badge uses: 0 before an answer, 1 after it,
  0 again once the ticket is opened, unchanged by a hidden note, and never counting anybody else's
  tickets.

WHAT IS NOT PROVEN HERE: no message is delivered to Discord. The recipient resolution, Discord's
own refusal of a closed inbox and the transport of the message are exercised on a live guild only.
"""
from __future__ import annotations

import pytest

from core.actions import TRANSPORT_DISCORD, TRANSPORT_WEB

import plugins.tickets.actions as ticket_actions
from plugins.tickets import gate
from services.webservice.scope import Scope
from test_tickets_actions import (  # noqa: F401 - the driver's double, reused on purpose
    _Bus,
    bot,
    config,
    fleet,
    make_ctx as base_ctx,
    open_one,
    pool,
    reporter,
    staff,
    store,
)

#: The site a ticket is filed from, and the origin the installation states for itself.
SITE_KEY = "hosta"
ORIGIN = "https://fleet.example.org"


class _ConfigNode:
    """A node carrying the ONE field a notice reads: the configuration directory."""

    apool = None

    def __init__(self, config_dir):
        self.config_dir = str(config_dir)


@pytest.fixture
def config_dir(tmp_path):
    """A config directory carrying ONE group site and the installation's public origin."""
    (tmp_path / "site.yaml").write_text(
        f"sites:\n  root:\n    slug: ''\n  {SITE_KEY}:\n    slug: host-a\n", encoding="utf-8")
    services = tmp_path / "services"
    services.mkdir()
    (services / "webservice.yaml").write_text(
        f"DEFAULT:\n  auth:\n    public_base_url: {ORIGIN}/\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def sent(monkeypatch):
    """The Discord half is ON and every direct message is recorded instead of delivered."""
    delivered: list[tuple] = []

    async def record(discord_id, text):
        delivered.append((discord_id, text))
        return True

    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: object())
    monkeypatch.setattr(gate, "send_direct_message", record)
    return delivered


def visitor(pool, config_dir, *, subject: str = "4711"):
    """A reporter who signed in through Discord on a SITE page: an identity, no scope, no roles."""
    ctx = base_ctx(pool, transport=TRANSPORT_WEB, backend="discord", subject=subject, roles=(),
                   scope=None)
    ctx.node = _ConfigNode(config_dir)
    return ctx


def local(pool, config_dir, *, subject: str = "local-reporter"):
    """A reporter with a LOCAL account: an identity the site serves and Discord knows nothing of."""
    ctx = base_ctx(pool, transport=TRANSPORT_WEB, backend="local", subject=subject, roles=(),
                   scope=None)
    ctx.node = _ConfigNode(config_dir)
    return ctx


def staffer(pool, config_dir):
    """A ``DCS Admin`` of the queue, whose context carries the configuration directory."""
    ctx = staff(pool)
    ctx.node = _ConfigNode(config_dir)
    return ctx


async def filed_on_site(pool, config_dir, *, site_key: str | None = SITE_KEY,
                        subject: str = "4711") -> int:
    """One ticket filed through the website, optionally naming the site it came from."""
    result = await ticket_actions.open_ticket(visitor(pool, config_dir, subject=subject),
                                              ticket_type="bug", subject="SRS-1",
                                              body="Please look.", site_key=site_key)
    assert result.success, result.message
    return int(result.data["ticket_id"])


async def filed_on_discord(pool, config_dir, *, subject: str = "4711") -> int:
    """One ticket filed from the Discord panel: the channel itself is its conversation."""
    ctx = base_ctx(pool, transport=TRANSPORT_DISCORD, backend="discord", subject=subject)
    ctx.node = _ConfigNode(config_dir)
    result = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="Please look.")
    assert result.success, result.message
    return int(result.data["ticket_id"])


def link_of(ticket_id: int) -> str:
    """The address the site's own block and the installation's origin build."""
    return f"{ORIGIN}/host-a/tickets/{ticket_id}"


# ------------------------------------------------ 1. the reporter's answer message

@pytest.mark.asyncio
async def test_a_staff_answer_dms_the_reporter_with_the_ticket_link(pool, store, bot, config,
                                                                    config_dir, sent):
    ticket_id = await filed_on_site(pool, config_dir)

    reply = await ticket_actions.post_ticket_reply(staffer(pool, config_dir), ticket_id=ticket_id,
                                                   body="Looking into it now.")

    assert reply.success, reply.message
    assert sent == [(4711, f"Your ticket #{ticket_id} has a new answer.\n{link_of(ticket_id)}")]


@pytest.mark.asyncio
async def test_a_staff_answer_to_a_discord_ticket_sends_nothing(pool, store, bot, config,
                                                               config_dir, sent):
    """A Discord ticket's conversation is its channel: the reporter is already there, no DM."""
    ticket_id = await filed_on_discord(pool, config_dir)
    assert store.messages_of(ticket_id)[0]["source"] == "discord", \
        "the opening message records the door the ticket came through"

    reply = await ticket_actions.post_ticket_reply(staffer(pool, config_dir), ticket_id=ticket_id,
                                                   body="Answered in the channel.")

    assert reply.success, reply.message
    assert sent == []


@pytest.mark.asyncio
async def test_a_staff_answer_to_a_console_ticket_sends_nothing(pool, store, bot, config,
                                                               config_dir, sent):
    """The console has no reporter to mail: a ticket it filed names no website visitor."""
    ctx = base_ctx(pool, transport=TRANSPORT_WEB, backend="local", subject="console",
                   roles=("Admin",), scope=Scope.everything())
    ctx.node = _ConfigNode(config_dir)
    opened = await ticket_actions.open_ticket(ctx, ticket_type="bug", subject="SRS-1",
                                              body="Please look.", site_key=SITE_KEY)
    assert opened.success, opened.message
    ticket_id = int(opened.data["ticket_id"])
    assert store.messages_of(ticket_id)[0]["source"] == "console", \
        "the opening message records the door the ticket came through"

    reply = await ticket_actions.post_ticket_reply(staffer(pool, config_dir), ticket_id=ticket_id,
                                                  body="Answered in the console.")

    assert reply.success, reply.message
    assert sent == []


@pytest.mark.asyncio
async def test_a_hidden_note_never_reaches_the_reporter(pool, store, bot, config, config_dir, sent):
    """A note is staff-only: nothing of it is posted in the channel, so nothing of it is mailed."""
    ticket_id = await filed_on_site(pool, config_dir)

    note = await ticket_actions.post_ticket_reply(staffer(pool, config_dir), ticket_id=ticket_id,
                                                  body="internal words", hidden=True)

    assert note.success, note.message
    assert sent == []


@pytest.mark.asyncio
async def test_a_reporters_own_reply_dms_nobody(pool, store, bot, config, config_dir, sent):
    """The reporter talking to the desk is not an answer to themselves."""
    ticket_id = await filed_on_site(pool, config_dir)

    reply = await ticket_actions.post_ticket_reply(visitor(pool, config_dir), ticket_id=ticket_id,
                                                   body="Any news?")

    assert reply.success, reply.message
    assert sent == []


@pytest.mark.asyncio
async def test_a_local_reporter_has_no_inbox_to_reach(pool, store, bot, config, config_dir, sent):
    """No Discord id, no message: the site badge is what covers that reporter."""
    result = await ticket_actions.open_ticket(local(pool, config_dir), ticket_type="bug",
                                              subject="SRS-1", body="Please look.",
                                              site_key=SITE_KEY)
    assert result.success, result.message
    ticket_id = int(result.data["ticket_id"])
    assert store.tickets[ticket_id]["reporter_discord_id"] is None

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                   ticket_id=ticket_id, body="ok")).success

    assert sent == []


@pytest.mark.asyncio
async def test_the_notice_goes_without_a_link_when_the_ticket_named_no_site(
        pool, store, bot, config, config_dir, sent):
    """``site_key`` decides the LINK, never whether the message is sent."""
    ticket_id = await filed_on_site(pool, config_dir, site_key=None)

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                   ticket_id=ticket_id, body="ok")).success

    assert sent == [(4711, f"Your ticket #{ticket_id} has a new answer.")]


@pytest.mark.asyncio
async def test_a_site_with_no_slug_is_linked_under_its_own_key(pool, store, bot, config,
                                                              config_dir, sent):
    """The catalogue serves a slug-less block under its KEY, so the link says the same."""
    (config_dir / "site.yaml").write_text(
        f"sites:\n  root:\n    slug: ''\n  {SITE_KEY}:\n    group_role: Host A\n", encoding="utf-8")
    ticket_id = await filed_on_site(pool, config_dir)

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                   ticket_id=ticket_id, body="ok")).success

    assert sent == [(4711, f"Your ticket #{ticket_id} has a new answer.\n"
                           f"{ORIGIN}/{SITE_KEY}/tickets/{ticket_id}")]


@pytest.mark.asyncio
async def test_a_ticket_from_the_root_site_is_linked_at_the_installation_root(
        pool, store, bot, config, config_dir, sent):
    """The site keyed ``root`` is served at ``/``: its tickets live at ``/tickets/<id>``."""
    ticket_id = await filed_on_site(pool, config_dir, site_key="root")

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                   ticket_id=ticket_id, body="ok")).success

    assert sent == [(4711, f"Your ticket #{ticket_id} has a new answer.\n"
                           f"{ORIGIN}/tickets/{ticket_id}")]


@pytest.mark.asyncio
async def test_a_site_the_catalogue_no_longer_carries_sends_the_sentence_without_a_link(
        pool, store, bot, config, config_dir, sent):
    """The link is the SITE's own address: a site that is gone leaves no address to give."""
    ticket_id = await filed_on_site(pool, config_dir)
    (config_dir / "site.yaml").write_text("sites:\n  other:\n    slug: other\n", encoding="utf-8")

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                   ticket_id=ticket_id, body="ok")).success

    assert sent == [(4711, f"Your ticket #{ticket_id} has a new answer.")]


@pytest.mark.asyncio
async def test_a_switched_off_site_sends_the_sentence_without_a_link(pool, store, bot, config,
                                                                     config_dir, sent):
    """A block that says ``enabled: false`` registers no route, so its tickets have no address.

    The message is the same sentence-alone shape a ticket with no site key already sends.
    """
    ticket_id = await filed_on_site(pool, config_dir)
    (config_dir / "site.yaml").write_text(
        f"sites:\n  root:\n    slug: ''\n  {SITE_KEY}:\n    slug: host-a\n    enabled: false\n",
        encoding="utf-8")

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                   ticket_id=ticket_id, body="ok")).success

    assert sent == [(4711, f"Your ticket #{ticket_id} has a new answer.")]
    assert "://" not in sent[0][1], "a switched-off site has no page to link to"


@pytest.mark.asyncio
async def test_a_block_that_states_no_enabled_keeps_the_link(pool, store, bot, config,
                                                             config_dir, sent):
    """The switch's own default is ON: an absent key is a served site, not a switched-off one."""
    document = (config_dir / "site.yaml").read_text(encoding="utf-8")
    assert "enabled" not in document
    ticket_id = await filed_on_site(pool, config_dir)

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                   ticket_id=ticket_id, body="ok")).success

    assert sent == [(4711, f"Your ticket #{ticket_id} has a new answer.\n{link_of(ticket_id)}")]


@pytest.mark.asyncio
async def test_an_installation_with_no_public_origin_sends_the_sentence_alone(
        pool, store, bot, config, config_dir, sent, caplog):
    """No origin configured, no absolute link: a path is not an address in a private message."""
    ticket_id = await filed_on_site(pool, config_dir)
    (config_dir / "services" / "webservice.yaml").unlink()

    with caplog.at_level("WARNING", logger="plugins.tickets.actions"):
        assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                       ticket_id=ticket_id, body="ok")).success

    assert sent == [(4711, f"Your ticket #{ticket_id} has a new answer.")]
    warnings = [record for record in caplog.records
                if record.levelname == "WARNING" and "auth.public_base_url" in record.getMessage()]
    assert len(warnings) == 1, "a missing origin is ONE warning naming the key"


# ------------------------------------------------- 2. the new responsible member's message

@pytest.mark.asyncio
async def test_a_forward_dms_the_new_responsible_member(pool, store, bot, config, config_dir, sent):
    ticket_id = await filed_on_site(pool, config_dir)
    holder = staffer(pool, config_dir)
    assert (await ticket_actions.post_ticket_reply(holder, ticket_id=ticket_id, body="on it")).success
    sent.clear()                          # the answer's own message, already pinned above

    moved = await ticket_actions.forward_ticket(holder, ticket_id=ticket_id,
                                               to_key="discord:222", to_name="Deputy Dan")

    assert moved.success, moved.message
    assert sent == [(222, f"Ticket #{ticket_id} has been handed to you.\n{link_of(ticket_id)}")]


@pytest.mark.asyncio
async def test_a_forward_to_a_non_discord_identity_dms_nobody(pool, store, bot, config, config_dir,
                                                             sent):
    """A ``local:`` member has no Discord id, so there is no inbox to reach."""
    ticket_id = await filed_on_site(pool, config_dir)
    holder = staffer(pool, config_dir)
    assert (await ticket_actions.post_ticket_reply(holder, ticket_id=ticket_id, body="on it")).success
    sent.clear()

    moved = await ticket_actions.forward_ticket(holder, ticket_id=ticket_id,
                                                to_key="local:deputy", to_name="Deputy Dan")

    assert moved.success, moved.message
    assert sent == []


# ------------------------------------------------------- 3. nothing fails or rolls back a write

@pytest.mark.asyncio
async def test_with_the_discord_half_off_nothing_is_sent_and_the_write_lands(
        pool, store, bot, config, config_dir, sent, monkeypatch):
    """A bot-less install is a silent no-op — never an error, never a lost row."""
    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: None)
    ticket_id = await filed_on_site(pool, config_dir)

    reply = await ticket_actions.post_ticket_reply(staffer(pool, config_dir), ticket_id=ticket_id,
                                                   body="answered anyway")
    moved = await ticket_actions.forward_ticket(staffer(pool, config_dir), ticket_id=ticket_id,
                                                to_key="discord:222", to_name="Deputy Dan")

    assert reply.success, reply.message
    assert moved.success, moved.message
    assert sent == []
    bodies = [message["body"] for message in store.messages_of(ticket_id)]
    assert "answered anyway" in bodies


@pytest.mark.asyncio
async def test_an_undeliverable_message_leaves_the_ticket_written(pool, store, bot, config,
                                                                 config_dir, monkeypatch, caplog):
    """Closed DMs are Discord's refusal, not the desk's: one WARNING, and the row stands."""
    token = config_dir                        # the ticket must come from the site the link names
    ticket_id = await filed_on_site(pool, token)

    class _ClosedInbox:
        async def send(self, text):
            raise RuntimeError("Cannot send messages to this user")

    class _DmBot:
        def get_user(self, user_id):
            return _ClosedInbox()

    monkeypatch.setattr(gate, "discord_bridge", lambda cog=None: object())
    monkeypatch.setattr(gate, "running_bot", lambda: _DmBot())

    with caplog.at_level("WARNING", logger="plugins.tickets.gate"):
        reply = await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                       ticket_id=ticket_id, body="still answered")

    assert reply.success, "an undeliverable message must never fail the write"
    assert any(message["body"] == "still answered" for message in store.messages_of(ticket_id))
    warnings = [record for record in caplog.records
                if record.levelname == "WARNING" and "direct message" in record.getMessage()]
    assert len(warnings) == 1, [record.getMessage() for record in caplog.records]


# ------------------------------------------------- 4. the reporter's own unread count

@pytest.mark.asyncio
async def test_the_reporters_count_rises_on_an_answer_and_falls_when_they_look(
        pool, store, bot, config, config_dir, sent):
    """One number, the caller's OWN tickets, and the same seen marker the staff badge reads."""
    ticket_id = await filed_on_site(pool, config_dir)

    before = await ticket_actions.ticket_unread_mine(visitor(pool, config_dir))
    assert before.success, before.message
    assert before.data == {"count": 0}, "a ticket nobody answered is not unread"

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                   ticket_id=ticket_id, body="here you go")).success
    answered = await ticket_actions.ticket_unread_mine(visitor(pool, config_dir))
    assert answered.data == {"count": 1}

    opened = await ticket_actions.get_ticket(visitor(pool, config_dir), ticket_id=ticket_id)
    assert opened.success, opened.message
    looked = await ticket_actions.ticket_unread_mine(visitor(pool, config_dir))
    assert looked.data == {"count": 0}, "opening the ticket is what clears the badge"


@pytest.mark.asyncio
async def test_a_hidden_note_never_raises_the_reporters_count(pool, store, bot, config, config_dir,
                                                             sent):
    ticket_id = await filed_on_site(pool, config_dir)

    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir), ticket_id=ticket_id,
                                                   body="internal", hidden=True)).success

    badge = await ticket_actions.ticket_unread_mine(visitor(pool, config_dir))
    assert badge.data == {"count": 0}


@pytest.mark.asyncio
async def test_another_reporters_tickets_never_count(pool, store, bot, config, config_dir, sent):
    """The figure is scoped to the caller: somebody else's answer is somebody else's badge."""
    theirs = await filed_on_site(pool, config_dir, subject="8888")
    assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir), ticket_id=theirs,
                                                   body="for them")).success

    mine = await ticket_actions.ticket_unread_mine(visitor(pool, config_dir, subject="4711"))
    assert mine.data == {"count": 0}

    theirs_badge = await ticket_actions.ticket_unread_mine(visitor(pool, config_dir, subject="8888"))
    assert theirs_badge.data == {"count": 1}


@pytest.mark.asyncio
async def test_three_answers_on_one_ticket_are_still_one_ticket_to_open(pool, store, bot, config,
                                                                       config_dir, sent):
    ticket_id = await filed_on_site(pool, config_dir)
    for body in ("one", "two", "three"):
        assert (await ticket_actions.post_ticket_reply(staffer(pool, config_dir),
                                                       ticket_id=ticket_id, body=body)).success

    badge = await ticket_actions.ticket_unread_mine(visitor(pool, config_dir))
    assert badge.data == {"count": 1}


@pytest.mark.asyncio
async def test_a_caller_with_no_identity_earns_the_signed_in_refusal(pool, store, bot, config,
                                                                     config_dir):
    """"Nothing of yours" and "nobody" are different answers, exactly as ``mine`` has it."""
    anonymous = base_ctx(pool, backend="", subject="")
    anonymous.node = _ConfigNode(config_dir)

    refused = await ticket_actions.ticket_unread_mine(anonymous)

    assert refused.success is False
    assert refused.message == ticket_actions.SIGNED_IN_ONLY
    assert refused.data.get("count") is None, "a refusal must not answer a figure"
