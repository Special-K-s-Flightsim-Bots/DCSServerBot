"""Squadron applications: the Discord half of a join request.

The public site records the application and calls :func:`notify_commanders`; this module owns the
message and the two buttons in it. Everything that DECIDES lives on one path — the site's
:func:`services.webservice.site_reads.decide_application` — so a button here and a click there cannot
disagree about who won: the statement only updates a row that is still ``pending``, and an answer of
``None`` means somebody decided first.

The buttons are DYNAMIC ITEMS, not one persistent view per application: a view is registered once at
startup, so it must know every custom id in advance, while an application id only exists when a pilot
applies. ``DynamicItem`` builds the item from the custom id in the message, which is what lets a
button sent last week still work after a restart.
"""

import logging
import re

import discord

log = logging.getLogger(__name__)

#: ``sqapp:<ok|no>:<squadron id>:<application id>`` — the whole decision is in the custom id, so a
#: restarted bot can serve a button from a message it has never seen. The only builder of that id.
CUSTOM_ID = "sqapp:{action}:{squadron}:{application}"

#: One template PER BUTTON CLASS, each anchored on its own literal action. discord.py picks the
#: class that answers a click by matching these templates against the custom id in order, so two
#: classes sharing one pattern means the first one answers BOTH buttons. The literal prefix and
#: the anchored end are what keep the two sets of ids disjoint.
APPROVE_TEMPLATE = r"sqapp:ok:(?P<squadron>\d+):(?P<application>\d+)$"
DECLINE_TEMPLATE = r"sqapp:no:(?P<squadron>\d+):(?P<application>\d+)$"


async def _decide(bot, squadron_id: int, application_id: int, interaction: discord.Interaction,
                  approve: bool) -> None:
    """Approve or decline from a button, with the caller re-checked at click time."""
    from services.webservice import site_reads

    await interaction.response.defer(thinking=True, ephemeral=True)
    ucid = await bot.get_ucid_by_member(interaction.user)
    command = await site_reads.squadron_command(bot.apool, squadron_id, [ucid] if ucid else [])
    if not command or not command.get("rank"):
        await interaction.followup.send(
            "Only this squadron's CO or XO can answer its applications.", ephemeral=True)
        return
    decided = await site_reads.decide_application(bot.apool, squadron_id, application_id, ucid,
                                                  approve=approve, note="", via="discord")
    if not decided:
        await interaction.followup.send(
            "This application was already decided — somebody answered it first.", ephemeral=True)
        return
    answer = ("Approved" if approve else "Declined") + f" by {interaction.user.display_name}."
    message = interaction.message
    if message is not None:
        try:
            await interaction.followup.edit_message(message.id, content=message.content,
                                                    embed=_decided_embed(message, answer),
                                                    view=None)
        except discord.HTTPException:  # the message is gone or not ours: the decision stands
            log.debug("could not edit the squadron application message", exc_info=True)
    await _tell_applicant(bot, decided, command, approve)


def _decided_embed(message: discord.Message, answer: str) -> discord.Embed | None:
    if not message.embeds:
        return None
    embed = message.embeds[0].copy()
    embed.add_field(name="Decision", value=answer, inline=False)
    return embed


async def _tell_applicant(bot, decided: dict, command: dict, approve: bool) -> None:
    """The applicant's own answer: a DM on the same event, and the site holds the same row."""
    from services.webservice import site_reads

    ucid = decided.get("ucid")
    if not ucid:
        return
    discord_id = await site_reads.discord_id_for_ucid(bot.apool, ucid)
    if not discord_id:
        return
    try:
        user = bot.get_user(int(discord_id)) or await bot.fetch_user(int(discord_id))
    except (discord.HTTPException, ValueError):
        log.debug("applicant %s is not reachable by DM", ucid, exc_info=True)
        return
    name = command.get("name") or "the squadron"
    if approve:
        text = f"You are on the **{name}** roster. Welcome aboard."
    else:
        text = f"The **{name}** application was declined."
        if decided.get("decision_note"):
            text += f"\n\n> {decided['decision_note']}"
    try:
        await user.send(text)
    except discord.HTTPException:
        log.info("could not DM the applicant %s about their squadron application", ucid)


class ApproveButton(discord.ui.DynamicItem[discord.ui.Button],
                    template=APPROVE_TEMPLATE):
    """The Approve half of an application's message."""

    def __init__(self, squadron_id: int, application_id: int):
        self.squadron_id = squadron_id
        self.application_id = application_id
        super().__init__(discord.ui.Button(
            label="Approve", style=discord.ButtonStyle.success,
            custom_id=CUSTOM_ID.format(action="ok", squadron=squadron_id,
                                       application=application_id)))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: re.Match[str]):
        return cls(int(match["squadron"]), int(match["application"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _decide(interaction.client, self.squadron_id, self.application_id, interaction,
                      approve=True)


class DeclineButton(discord.ui.DynamicItem[discord.ui.Button],
                    template=DECLINE_TEMPLATE):
    """The Decline half of an application's message."""

    def __init__(self, squadron_id: int, application_id: int):
        self.squadron_id = squadron_id
        self.application_id = application_id
        super().__init__(discord.ui.Button(
            label="Decline", style=discord.ButtonStyle.secondary,
            custom_id=CUSTOM_ID.format(action="no", squadron=squadron_id,
                                       application=application_id)))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: re.Match[str]):
        return cls(int(match["squadron"]), int(match["application"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _decide(interaction.client, self.squadron_id, self.application_id, interaction,
                      approve=False)


def register(bot) -> None:
    """Make both buttons answer after a restart — called once from the plugin's ``cog_load``."""
    bot.add_dynamic_items(ApproveButton, DeclineButton)


async def notify_commanders(bot, squadron_id: int, application_id: int, squadron_name: str,
                            applicant: str, message: str | None, figures: str | None = None) -> int:
    """DM the CO and the XO with the application and its two buttons; answer how many went out.

    A DM that cannot be sent is logged and skipped — the application is already a row, and the
    management page is the inbox of record. Nothing here decides anything.
    """
    from services.webservice import site_reads

    embed = discord.Embed(title=f"Squadron application — {squadron_name}",
                          description=message or "(no message)")
    embed.add_field(name="Applicant", value=applicant or "unknown", inline=True)
    if figures:
        embed.add_field(name="On these servers", value=figures, inline=True)
    view = discord.ui.View(timeout=None)
    view.add_item(ApproveButton(squadron_id, application_id))
    view.add_item(DeclineButton(squadron_id, application_id))
    sent = 0
    for ucid in await site_reads.squadron_commanders_ucids(bot.apool, squadron_id):
        discord_id = await site_reads.discord_id_for_ucid(bot.apool, ucid)
        if not discord_id:
            continue
        try:
            user = bot.get_user(int(discord_id)) or await bot.fetch_user(int(discord_id))
            await user.send(embed=embed, view=view)
            sent += 1
        except (discord.HTTPException, ValueError):
            log.info("could not DM a commander of squadron %s", squadron_id, exc_info=True)
    return sent
