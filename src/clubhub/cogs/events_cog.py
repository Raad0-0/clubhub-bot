"""Events Cog managing activity planning, RSVPs, and moderated Q&A."""

from __future__ import annotations

import io
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union
import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

from clubhub.services.event_calendar import (
    build_ics,
    google_calendar_url,
    parse_event_end,
    parse_event_start,
)

if TYPE_CHECKING:
    from clubhub.bot import ClubHubBot

logger = logging.getLogger("clubhub.events")


class EventQuestionModal(ui.Modal, title="Ask a Question"):
    """Modal for members to submit questions about an event."""

    def __init__(self, cog: EventsCog, event_id: int):
        super().__init__()
        self.cog = cog
        self.event_id = event_id

        self.question_input = ui.TextInput(
            label="Your Question",
            placeholder="Ask organizers about this event (time, prep, details)...",
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=True,
        )
        self.add_item(self.question_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await self.cog.handle_question_submission(
            interaction=interaction,
            event_id=self.event_id,
            question=self.question_input.value.strip(),
        )


class EventQuestionReplyModal(ui.Modal):
    """Modal for organizers to send a personal response to the asking member."""

    def __init__(
        self,
        cog: EventsCog,
        user_id: int,
        user_name: str,
        event_title: str,
        question_id: Optional[int] = None,
    ):
        super().__init__(title=f"Reply to {user_name}"[:45])
        self.cog = cog
        self.user_id = user_id
        self.user_name = user_name
        self.event_title = event_title
        self.question_id = question_id

        self.reply_input = ui.TextInput(
            label="Your Answer",
            placeholder=f"Type your personal answer for {user_name}...",
            style=discord.TextStyle.paragraph,
            max_length=1500,
            required=True,
        )
        self.add_item(self.reply_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        user = interaction.client.get_user(self.user_id)
        if not user:
            try:
                user = await interaction.client.fetch_user(self.user_id)
            except Exception:
                user = None

        reply_text = self.reply_input.value.strip()

        dm_sent = False
        if user:
            try:
                dm_embed = discord.Embed(
                    title=f"📬 Answer regarding '{self.event_title}'",
                    description=reply_text,
                    color=self.cog.config.community.branding.color,
                    timestamp=datetime.now(timezone.utc),
                )
                dm_embed.set_footer(
                    text=f"Answered by {interaction.user.display_name} • Event Organizer"
                )
                await user.send(embed=dm_embed)
                dm_sent = True
            except Exception:
                dm_sent = False

        if self.question_id:
            await self.cog.db.review_event_question(
                self.question_id,
                status="answered",
                reviewer_id=interaction.user.id,
                guild_id=interaction.guild.id if interaction.guild else None,
            )

        if dm_sent:
            await interaction.followup.send(
                f"✅ **Your answer was sent directly to {user.mention} via DM!**",
                ephemeral=True,
            )
            # Update the question card in the channel
            if interaction.message and interaction.message.embeds:
                embed = interaction.message.embeds[0]
                embed.color = self.cog.config.community.branding.accent_color
                embed.add_field(
                    name="Status",
                    value=f"✅ Answered by {interaction.user.mention} (DM sent)",
                    inline=False,
                )
                await interaction.message.edit(embed=embed, view=None)
        else:
            await interaction.followup.send(
                f"⚠️ Could not send a DM to the member (their DMs may be closed).\n"
                f"Please reply to {f'<@{self.user_id}>'} directly in the text channel!",
                ephemeral=True,
            )


class EventQuestionNotifyView(ui.View):
    """Interactive controls attached to event question notifications in the organizer channel."""

    def __init__(
        self,
        cog: Optional[EventsCog] = None,
        user_id: Optional[int] = None,
        user_name: Optional[str] = None,
        event_title: Optional[str] = None,
        question_id: Optional[int] = None,
    ):
        super().__init__(timeout=None)
        self.cog = cog
        self.user_id = user_id
        self.user_name = user_name
        self.event_title = event_title
        self.question_id = question_id

    @ui.button(
        label="Reply via DM",
        style=discord.ButtonStyle.primary,
        emoji="💬",
        custom_id="clubhub:event_qa_reply_dm",
    )
    async def reply_dm(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog:
            return
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may reply to event questions.", ephemeral=True
            )
            return

        user_id = self.user_id
        user_name = self.user_name or "Member"
        event_title = self.event_title or "Community Event"

        if not user_id and interaction.message and interaction.message.embeds:
            embed = interaction.message.embeds[0]
            if "**From:**" in (embed.description or ""):
                try:
                    part = embed.description.split("**From:**")[1].split("\n")[0]
                    if "<@" in part:
                        user_id = int(part.split("<@")[1].split(">")[0].lstrip("!"))
                except Exception:
                    pass

        if not user_id:
            await interaction.response.send_message(
                "Could not determine the member ID. Please reply to them directly in the text channel.",
                ephemeral=True,
            )
            return

        modal = EventQuestionReplyModal(
            self.cog,
            user_id=user_id,
            user_name=user_name,
            event_title=event_title,
            question_id=self.question_id,
        )
        await interaction.response.send_modal(modal)


# Compatibility alias
EventQuestionReviewView = EventQuestionNotifyView


class EventRsvpView(ui.View):
    """Persistent interactive RSVP buttons for published events."""

    def __init__(self, cog: Optional[EventsCog] = None, event_id: Optional[int] = None):
        super().__init__(timeout=None)
        self.cog = cog
        self.event_id = event_id

    async def _handle_rsvp(self, interaction: discord.Interaction, response_type: str) -> None:
        if not self.cog:
            return
        assert interaction.message is not None
        # Extract event_id from message or button
        event_id = self.event_id
        if not event_id:
            # Parse from embed footer if available
            if interaction.message.embeds:
                footer = interaction.message.embeds[0].footer.text or ""
                if "Event ID: " in footer:
                    try:
                        event_id = int(footer.split("Event ID: ")[1].split()[0])
                    except Exception:
                        pass

        if not event_id or not interaction.guild:
            await interaction.response.send_message("Event could not be determined.", ephemeral=True)
            return

        event = await self.cog.db.get_event_for_guild(event_id, interaction.guild.id)
        if not event:
            await interaction.response.send_message("Event not found on this server.", ephemeral=True)
            return

        await self.cog.db.set_rsvp(
            event_id=event_id,
            user_id=interaction.user.id,
            user_name=str(interaction.user.display_name),
            response=response_type,
            guild_id=interaction.guild.id,
        )

        labels = {"going": "Going 🎉", "maybe": "Maybe 🤔", "cant_attend": "Can't Attend 😔"}
        await interaction.response.send_message(
            f"Your RSVP has been updated to **{labels.get(response_type, response_type)}**!",
            ephemeral=True,
        )

        # Refresh RSVP counter on event message
        await self.cog.refresh_event_embed(interaction.message, event_id)

    @ui.button(
        label="Going",
        style=discord.ButtonStyle.success,
        custom_id="clubhub:rsvp_going",
        emoji="✅",
    )
    async def going_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_rsvp(interaction, "going")

    @ui.button(
        label="Maybe",
        style=discord.ButtonStyle.primary,
        custom_id="clubhub:rsvp_maybe",
        emoji="🤔",
    )
    async def maybe_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_rsvp(interaction, "maybe")

    @ui.button(
        label="Can't Attend",
        style=discord.ButtonStyle.secondary,
        custom_id="clubhub:rsvp_cant_attend",
        emoji="❌",
    )
    async def cant_attend_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self._handle_rsvp(interaction, "cant_attend")

    @ui.button(
        label="Ask a Question",
        style=discord.ButtonStyle.secondary,
        custom_id="clubhub:event_ask_question",
        emoji="❓",
    )
    async def ask_question_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog:
            return

        event_id = self.event_id
        if not event_id and interaction.message.embeds:
            footer = interaction.message.embeds[0].footer.text or ""
            if "Event ID: " in footer:
                try:
                    event_id = int(footer.split("Event ID: ")[1].split()[0])
                except Exception:
                    pass

        if not event_id or not interaction.guild:
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return

        event = await self.cog.db.get_event_for_guild(event_id, interaction.guild.id)
        if not event:
            await interaction.response.send_message("Event not found on this server.", ephemeral=True)
            return

        modal = EventQuestionModal(self.cog, event_id)
        await interaction.response.send_modal(modal)

    @ui.button(
        label="Check In",
        style=discord.ButtonStyle.success,
        custom_id="clubhub:event_checkin",
        emoji="🎟️",
        row=1,
    )
    async def checkin_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog or not interaction.guild:
            return
        event_id = _event_id_from_interaction(self.event_id, interaction)
        if not event_id:
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        ok, message = await self.cog.attempt_checkin(
            interaction.guild, interaction.user, event_id, method="button"
        )
        await interaction.response.send_message(
            ("✅ " if ok else "⚠️ ") + message, ephemeral=True
        )

    @ui.button(
        label="Code Check-In",
        style=discord.ButtonStyle.secondary,
        custom_id="clubhub:event_checkin_code",
        emoji="🔑",
        row=1,
    )
    async def checkin_code_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog:
            return
        event_id = _event_id_from_interaction(self.event_id, interaction)
        if not event_id:
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        await interaction.response.send_modal(
            EventCheckinCodeModal(self.cog, event_id)
        )

    @ui.button(
        label="Add to Calendar",
        style=discord.ButtonStyle.secondary,
        custom_id="clubhub:event_calendar",
        emoji="🗓️",
        row=1,
    )
    async def calendar_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog or not interaction.guild:
            return
        event_id = _event_id_from_interaction(self.event_id, interaction)
        event = (
            await self.cog.db.get_event_for_guild(event_id, interaction.guild.id)
            if event_id else None
        )
        if not event:
            await interaction.response.send_message("Event not found.", ephemeral=True)
            return
        ics, url = self.cog.calendar_payload(event)
        if not ics and not url:
            await interaction.response.send_message(
                "Calendar export is unavailable for this event (no parseable start time).",
                ephemeral=True,
            )
            return
        file = (
            discord.File(io.BytesIO(ics.encode("utf-8")),
                         filename=f"clubhub-event-{event_id}.ics")
            if ics else None
        )
        await interaction.response.send_message(
            f"🗓️ **{event['title']}**\nGoogle Calendar: {url}",
            file=file,
            ephemeral=True,
        )



def _event_id_from_interaction(
    view_event_id: Optional[int], interaction: discord.Interaction
) -> Optional[int]:
    if view_event_id:
        return view_event_id
    message = getattr(interaction, "message", None)
    if message is not None and getattr(message, "embeds", None):
        footer = message.embeds[0].footer.text or ""
        if "Event ID: " in footer:
            try:
                return int(footer.split("Event ID: ")[1].split()[0])
            except Exception:
                return None
    return None


class EventCheckinCodeModal(ui.Modal, title="Event Check-In"):
    """Code-word check-in submitted from the event card."""

    def __init__(self, cog: EventsCog, event_id: int):
        super().__init__()
        self.cog = cog
        self.event_id = event_id
        self.code_input = ui.TextInput(
            label="Code word announced by the organizer",
            max_length=32,
            required=True,
        )
        self.add_item(self.code_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "Check-in only works inside the server.", ephemeral=True
            )
            return
        ok, message = await self.cog.attempt_checkin(
            interaction.guild, interaction.user, self.event_id,
            method="code", code=self.code_input.value,
        )
        await interaction.response.send_message(
            ("✅ " if ok else "⚠️ ") + message, ephemeral=True
        )


class EventFeedbackCommentModal(ui.Modal, title="Event Feedback"):
    """Optional free-text comment; guild id is carried because feedback
    prompts arrive by DM, where interaction.guild is None."""

    def __init__(self, cog: EventsCog, event_id: int, guild_id: int):
        super().__init__()
        self.cog = cog
        self.event_id = event_id
        self.guild_id = guild_id
        self.comment_input = ui.TextInput(
            label="Your comment (optional detail)",
            style=discord.TextStyle.paragraph,
            max_length=1000,
            required=True,
        )
        self.add_item(self.comment_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, message = await self.cog.submit_feedback(
            self.guild_id, interaction.user, self.event_id,
            comment=self.comment_input.value.strip(),
        )
        await interaction.response.send_message(
            ("✅ " if ok else "⚠️ ") + message, ephemeral=True
        )


class EventFeedbackView(ui.View):
    """Persistent 1-5 star feedback buttons (sent by DM after conclude).

    The guild is resolved from the event row, since DMs have no guild.
    """

    def __init__(
        self, cog: Optional[EventsCog] = None,
        event_id: Optional[int] = None,
    ):
        super().__init__(timeout=None)
        self.cog = cog
        self.event_id = event_id

    async def _guild_id(self, event_id: int) -> Optional[int]:
        assert self.cog is not None
        event = await self.cog.db.get_event(event_id)
        return event["guild_id"] if event else None

    async def _rate(
        self, interaction: discord.Interaction, rating: int
    ) -> None:
        if not self.cog:
            return
        event_id = _event_id_from_interaction(self.event_id, interaction)
        if not event_id:
            await interaction.response.send_message(
                "Event could not be determined.", ephemeral=True
            )
            return
        guild_id = await self._guild_id(event_id)
        if guild_id is None:
            await interaction.response.send_message(
                "Event not found.", ephemeral=True
            )
            return
        ok, message = await self.cog.submit_feedback(
            guild_id, interaction.user, event_id, rating=rating
        )
        await interaction.response.send_message(
            ("✅ " if ok else "⚠️ ")
            + (f"You rated it {rating}⭐. " if ok else "")
            + message,
            ephemeral=True,
        )

    @ui.button(label="1⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:feedback_1")
    async def rate_1(self, interaction: discord.Interaction,
                     button: ui.Button) -> None:
        await self._rate(interaction, 1)

    @ui.button(label="2⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:feedback_2")
    async def rate_2(self, interaction: discord.Interaction,
                     button: ui.Button) -> None:
        await self._rate(interaction, 2)

    @ui.button(label="3⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:feedback_3")
    async def rate_3(self, interaction: discord.Interaction,
                     button: ui.Button) -> None:
        await self._rate(interaction, 3)

    @ui.button(label="4⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:feedback_4")
    async def rate_4(self, interaction: discord.Interaction,
                     button: ui.Button) -> None:
        await self._rate(interaction, 4)

    @ui.button(label="5⭐", style=discord.ButtonStyle.success,
               custom_id="clubhub:feedback_5")
    async def rate_5(self, interaction: discord.Interaction,
                     button: ui.Button) -> None:
        await self._rate(interaction, 5)

    @ui.button(label="Add a comment", style=discord.ButtonStyle.primary,
               emoji="💬", custom_id="clubhub:feedback_comment", row=1)
    async def comment_btn(self, interaction: discord.Interaction,
                          button: ui.Button) -> None:
        if not self.cog:
            return
        event_id = _event_id_from_interaction(self.event_id, interaction)
        if not event_id:
            await interaction.response.send_message(
                "Event could not be determined.", ephemeral=True
            )
            return
        guild_id = await self._guild_id(event_id)
        if guild_id is None:
            await interaction.response.send_message(
                "Event not found.", ephemeral=True
            )
            return
        await interaction.response.send_modal(
            EventFeedbackCommentModal(self.cog, event_id, guild_id)
        )


class DraftPublishView(ui.View):
    """Allows immediate one-click publishing of a newly created draft event."""

    def __init__(self, cog: Optional[EventsCog] = None, event_id: Optional[int] = None):
        super().__init__(timeout=600)
        self.cog = cog
        self.event_id = event_id

    @ui.button(
        label="Publish to #events Now",
        style=discord.ButtonStyle.success,
        emoji="🚀",
        custom_id="clubhub:publish_draft_now",
    )
    async def publish_now(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog or not self.event_id:
            await interaction.response.send_message("Event context missing.", ephemeral=True)
            return

        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may publish events.", ephemeral=True
            )
            return

        assert interaction.guild is not None
        result = await self.cog.publish_event_to_channel(interaction.guild, self.event_id)
        if result["success"]:
            button.disabled = True
            button.label = "Published ✅"
            await interaction.response.edit_message(view=self)
            warning = result.get("native_warning")
            await interaction.followup.send(
                f"🎉 **Event #{self.event_id} has been published to {result['channel_mention']}!**"
                + (f"\n⚠️ {warning}" if warning else ""),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"⚠️ Failed to publish event: {result['error']}", ephemeral=True
            )


def parse_and_validate_calendar_event(
    date_str: str, time_str: str, default_tz: str = "UTC"
) -> tuple[bool, str, Optional[int], Optional[str]]:
    """Parse and validate calendar date and time inputs.

    Returns (is_valid, formatted_display, unix_timestamp, error_message).
    Validates against real calendar dates and generates official Discord timestamp.
    """
    date_clean = date_str.strip()
    time_clean = time_str.strip()

    if not date_clean or not time_clean:
        return (
            False,
            "",
            None,
            "⚠️ Both Calendar Date and Time fields are required.",
        )

    combined = f"{date_clean} {time_clean}"
    try:
        from dateutil import parser as dt_parser
        dt = dt_parser.parse(combined, fuzzy=False)
    except Exception:
        return (
            False,
            "",
            None,
            (
                "⚠️ **Invalid Calendar Date or Time!**\n"
                "Please enter an official calendar date and time:\n"
                "• **Date format:** `YYYY-MM-DD` *(e.g. `2026-11-20`)*\n"
                "• **Time format:** `HH:MM AM/PM TZ` *(e.g. `06:30 PM UTC` or `18:30 UTC`)*"
            ),
        )

    if dt.tzinfo is None:
        try:
            from zoneinfo import ZoneInfo

            dt = dt.replace(tzinfo=ZoneInfo(default_tz))
        except Exception:
            dt = dt.replace(tzinfo=timezone.utc)

    unix_ts = int(dt.timestamp())
    dt_readable = dt.strftime("%Y-%m-%d %I:%M %p %Z").strip()
    formatted_display = f"<t:{unix_ts}:F> (<t:{unix_ts}:R>)\n📅 `{dt_readable}`"

    return True, formatted_display, unix_ts, None


class EventDetailManageView(ui.View):
    """Interactive controls for concluding, deleting, or cancelling an event."""

    def __init__(self, cog: EventsCog, event_id: int,
                 checkin_open: bool = False):
        super().__init__(timeout=300)
        self.cog = cog
        self.event_id = event_id
        if checkin_open:
            self.open_checkin_btn.disabled = True
            self.open_checkin_btn.label = "Check-In Open ✅"

    @ui.button(
        label="Open Check-In",
        style=discord.ButtonStyle.success,
        emoji="🎟️",
        custom_id="clubhub:btn_open_checkin",
    )
    async def open_checkin_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and Event Management may open check-in.", ephemeral=True
            )
            return
        assert interaction.guild is not None
        result = await self.cog.open_checkin(interaction.guild, self.event_id)
        if result["success"]:
            button.disabled = True
            button.label = "Check-In Open ✅"
            await interaction.response.edit_message(view=self)
            code_text = (
                f" Code word: **{result['code']}** — announce it at the venue; "
                f"members use **Code Check-In** or `!event checkin {self.event_id} <code>`."
                if result.get("code") else ""
            )
            await interaction.followup.send(
                f"🎟️ Check-in open for event #{self.event_id}. Members can tap "
                f"**Check In** on the event card.{code_text}",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(f"⚠️ {result['error']}", ephemeral=True)

    @ui.button(
        label="Conclude (Keep Record)",
        style=discord.ButtonStyle.primary,
        emoji="🏁",
        custom_id="clubhub:btn_conclude_event",
    )
    async def conclude_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and Event Management may conclude events.", ephemeral=True
            )
            return

        assert interaction.guild is not None
        result = await self.cog.conclude_event_action(interaction.guild, self.event_id)
        if result["success"]:
            button.disabled = True
            button.label = "Concluded ✅"
            await interaction.response.edit_message(view=self)
            await interaction.followup.send(
                f"🏁 **Event #{self.event_id} has been marked as CONCLUDED.**\n"
                f"The announcement remains in the events channel with final attendance records, and RSVPs are closed.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(f"⚠️ {result['error']}", ephemeral=True)

    @ui.button(
        label="Remove / Delete Event",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="clubhub:btn_delete_event",
    )
    async def delete_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and Event Management may delete events.", ephemeral=True
            )
            return

        assert interaction.guild is not None
        result = await self.cog.delete_event_action(interaction.guild, self.event_id)
        if result["success"]:
            for child in self.children:
                if isinstance(child, ui.Button):
                    child.disabled = True
            await interaction.response.edit_message(view=self)
            await interaction.followup.send(
                f"🗑️ **Event #{self.event_id} has been completely removed.**\n"
                f"The announcement message was deleted from the events channel and archived.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(f"⚠️ {result['error']}", ephemeral=True)

    @ui.button(
        label="Cancel Event",
        style=discord.ButtonStyle.secondary,
        emoji="🛑",
        custom_id="clubhub:btn_cancel_event",
    )
    async def cancel_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and Event Management may cancel events.", ephemeral=True
            )
            return

        assert interaction.guild is not None
        event = await self.cog.db.get_event_for_guild(self.event_id, interaction.guild.id)
        if not event:
            await interaction.response.send_message(f"Event #{self.event_id} not found.", ephemeral=True)
            return

        await self.cog.cancel_event_action(interaction.guild, self.event_id)

        button.disabled = True
        button.label = "Cancelled 🛑"
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(f"🛑 Event #{self.event_id} has been cancelled.", ephemeral=True)

    @ui.button(
        label="RSVP Breakdown",
        style=discord.ButtonStyle.secondary,
        emoji="📊",
        custom_id="clubhub:btn_rsvp_breakdown",
    )
    async def rsvp_summary_btn(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and Event Management may view summaries.", ephemeral=True
            )
            return

        if not interaction.guild:
            await interaction.response.send_message("This can only be used in a server.", ephemeral=True)
            return
        event = await self.cog.db.get_event_for_guild(self.event_id, interaction.guild.id)
        if not event:
            await interaction.response.send_message(f"Event #{self.event_id} not found.", ephemeral=True)
            return

        rsvps = await self.cog.db.get_event_rsvps_summary(self.event_id)
        embed = discord.Embed(
            title=f"RSVP Breakdown: {event['title']} (#{self.event_id})",
            color=self.cog.config.community.branding.color,
        )
        embed.add_field(
            name=f"Going ({len(rsvps['going'])})",
            value="\n".join(f"• {u}" for u in rsvps["going"]) if rsvps["going"] else "None",
            inline=False,
        )
        embed.add_field(
            name=f"Maybe ({len(rsvps['maybe'])})",
            value="\n".join(f"• {u}" for u in rsvps["maybe"]) if rsvps["maybe"] else "None",
            inline=False,
        )
        embed.add_field(
            name=f"Can't Attend ({len(rsvps['cant_attend'])})",
            value="\n".join(f"• {u}" for u in rsvps["cant_attend"]) if rsvps["cant_attend"] else "None",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


class EventSelectDropdown(ui.Select):
    """Dropdown menu to choose an event to manage."""

    def __init__(self, cog: EventsCog, events: List[Dict[str, Any]]):
        self.cog = cog
        options = []
        for e in events[:25]:
            status_emoji = {
                "published": "🟢",
                "draft": "🟡",
                "concluded": "🏁",
                "cancelled": "🔴",
            }.get(e.get("status", ""), "📅")
            label = f"#{e['event_id']}: {e['title'][:45]}"
            desc = f"{status_emoji} {e.get('status', '').capitalize()} | {e['location'][:30]}"
            options.append(discord.SelectOption(label=label, value=str(e["event_id"]), description=desc[:100]))

        super().__init__(
            placeholder="Choose an event to manage...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        event_id = int(self.values[0])
        if not interaction.guild:
            await interaction.response.send_message("This can only be used in a server.", ephemeral=True)
            return
        event = await self.cog.db.get_event_for_guild(event_id, interaction.guild.id)
        if not event:
            await interaction.response.send_message(f"Event #{event_id} not found.", ephemeral=True)
            return

        embed = await self.cog.build_event_detail_embed(event)
        view = EventDetailManageView(self.cog, event_id, checkin_open=bool(event.get("checkin_opened_at")) and not event.get("checkin_closed_at"))
        await interaction.response.send_message(
            f"🛠️ **Managing Event #{event_id}** — Choose an action below:",
            embed=embed,
            view=view,
            ephemeral=True,
        )


class EventManagerDashboardView(ui.View):
    """View containing dropdown to select and manage community events."""

    def __init__(self, cog: EventsCog, events: List[Dict[str, Any]]):
        super().__init__(timeout=300)
        self.cog = cog
        self.add_item(EventSelectDropdown(cog, events))


class EventCreateLaunchView(ui.View):
    """View containing interactive buttons to open the event creation modal, view events, or manage events."""

    def __init__(self, cog: Optional[EventsCog] = None):
        super().__init__(timeout=None)
        self.cog = cog

    @ui.button(
        label="Open Event Creation Form",
        style=discord.ButtonStyle.primary,
        emoji="📅",
        custom_id="clubhub:launch_event_create",
        row=0,
    )
    async def open_form(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog:
            return
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may create community events.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(EventCreateModal(self.cog))

    @ui.button(
        label="View Event List",
        style=discord.ButtonStyle.secondary,
        emoji="📋",
        custom_id="clubhub:launch_event_list",
        row=0,
    )
    async def view_list(self, interaction: discord.Interaction, button: ui.Button) -> None:
        if not self.cog:
            return
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may view event records.",
                ephemeral=True,
            )
            return
        assert interaction.guild is not None
        events = await self.cog.db.get_events_for_guild(interaction.guild.id)
        if not events:
            await interaction.response.send_message(
                "📅 No events found on this server. Click **Open Event Creation Form** to plan one!",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title=f"Community Events ({interaction.guild.name})",
            color=self.cog.config.community.branding.color,
        )
        lines = []
        for e in events[:15]:
            status_badge = {
                "published": "🟢 Published",
                "draft": "🟡 Draft",
                "concluded": "🏁 Concluded",
                "cancelled": "🔴 Cancelled",
            }.get(e.get("status", ""), e.get("status", ""))
            lines.append(
                f"**#{e['event_id']} {e['title']}** — {status_badge}\n"
                f"🕒 {e['event_time']} | 📍 {e['location']}"
            )
        embed.description = "\n\n".join(lines)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @ui.button(
        label="Manage Events",
        style=discord.ButtonStyle.secondary,
        emoji="⚙️",
        custom_id="clubhub:launch_event_manage",
        row=0,
    )
    async def manage_events_btn(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        if not self.cog:
            return
        if not self.cog.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may manage events.",
                ephemeral=True,
            )
            return
        assert interaction.guild is not None
        events = await self.cog.db.get_events_for_guild(interaction.guild.id)
        if not events:
            await interaction.response.send_message(
                "📅 No active events found on this server. Click **Open Event Creation Form** to create one!",
                ephemeral=True,
            )
            return

        view = EventManagerDashboardView(self.cog, events)
        await interaction.response.send_message(
            "⚙️ **Event Management Dashboard**\nSelect an event from the dropdown below to conclude it (keep as completed record) or remove it from the channel:",
            view=view,
            ephemeral=True,
        )


class EventCreateModal(ui.Modal, title="Create Community Event Draft"):
    """Modal for organizers to create an event draft with official calendar date validation."""

    def __init__(self, cog: EventsCog):
        super().__init__()
        self.cog = cog

        self.title_input = ui.TextInput(
            label="Event Title",
            placeholder="e.g. Monthly General Meeting / Python Workshop",
            max_length=120,
            required=True,
        )
        self.date_input = ui.TextInput(
            label="📅 Calendar Date (YYYY-MM-DD)",
            placeholder="e.g. 2026-11-20 (Year-Month-Day)",
            max_length=25,
            required=True,
        )
        self.time_input = ui.TextInput(
            label="🕒 Time & Timezone (HH:MM AM/PM TZ)",
            placeholder="e.g. 06:30 PM UTC  or  18:30 EST",
            max_length=30,
            required=True,
        )
        self.location_input = ui.TextInput(
            label="📍 Location / Channel",
            placeholder="e.g. Main Auditorium / Community Lounge / VC #Auditorium",
            max_length=100,
            required=True,
        )
        self.desc_input = ui.TextInput(
            label="📝 Description & Agenda",
            placeholder="Outline topics covered, prerequisites, or schedule...",
            style=discord.TextStyle.paragraph,
            max_length=1200,
            required=True,
        )

        self.add_item(self.title_input)
        self.add_item(self.date_input)
        self.add_item(self.time_input)
        self.add_item(self.location_input)
        self.add_item(self.desc_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None

        is_valid, formatted_time, unix_ts, err_msg = parse_and_validate_calendar_event(
            self.date_input.value, self.time_input.value,
            default_tz=self.cog.config.events.default_timezone,
        )
        if not is_valid:
            await interaction.response.send_message(err_msg or "Invalid date format.", ephemeral=True)
            return

        event_id = await self.cog.db.create_event(
            guild_id=interaction.guild.id,
            organizer_id=interaction.user.id,
            organizer_name=str(interaction.user.display_name),
            title=self.title_input.value.strip(),
            description=self.desc_input.value.strip(),
            event_time=formatted_time,
            location=self.location_input.value.strip(),
            audience="public",
            status="draft",
            starts_at=(
                datetime.fromtimestamp(unix_ts, tz=timezone.utc).isoformat()
                if unix_ts else None
            ),
        )

        embed = discord.Embed(
            title=f"Draft Event #{event_id}: {self.title_input.value.strip()}",
            description=self.desc_input.value.strip(),
            color=self.cog.config.community.branding.color,
        )
        embed.add_field(name="🕒 Date & Time", value=formatted_time, inline=False)
        embed.add_field(name="📍 Location", value=self.location_input.value.strip(), inline=True)
        embed.set_footer(text=f"Event ID: {event_id} | Status: Draft")

        view = DraftPublishView(self.cog, event_id)
        await interaction.response.send_message(
            f"✅ **Event draft #{event_id} created successfully!**\n"
            f"Review the draft below and click **Publish to #events Now** or run `!event publish {event_id}`.",
            embed=embed,
            view=view,
            ephemeral=True,
        )


class EventsCog(commands.Cog, name="Events"):
    """Organizer tools for event scheduling, RSVP management, and Q&A."""

    def __init__(self, bot: ClubHubBot):
        self.bot = bot
        self.config = bot.config
        self.db = bot.db
        try:
            if not self.event_worker.is_running():
                self.event_worker.start()
        except RuntimeError:
            # Constructed outside a running loop (unit tests); the worker
            # is started by setup() in production via cog load.
            pass

    def cog_unload(self) -> None:
        self.event_worker.cancel()

    def is_user_organizer(self, user: Union[discord.User, discord.Member]) -> bool:
        if not isinstance(user, discord.Member) and not hasattr(user, "guild_permissions"):
            return False
        guild_perms = getattr(user, "guild_permissions", None)
        if guild_perms and getattr(guild_perms, "administrator", False):
            return True
        admin_roles = [str(r).lower() for r in self.config.roles.admin_roles]
        organizer_roles = [str(r).lower() for r in self.config.roles.organizer_roles]
        allowed_names = set(admin_roles + organizer_roles + ["event management", "admin", "administrator"])
        for r in getattr(user, "roles", []):
            if (
                r.name.lower() in allowed_names
                or r.id in self.config.roles.admin_roles
                or r.id in self.config.roles.organizer_roles
            ):
                return True
        return False

    def _resolve_channel(
        self, guild: discord.Guild, channel_ref: Union[str, int]
    ) -> Optional[discord.TextChannel]:
        if isinstance(channel_ref, int) or (isinstance(channel_ref, str) and channel_ref.isdigit()):
            ch = guild.get_channel(int(channel_ref))
            if isinstance(ch, discord.TextChannel):
                return ch
        name = str(channel_ref).lower().lstrip("#")
        return discord.utils.find(lambda c: c.name.lower() == name, guild.text_channels)

    async def setup_or_get_management_channel(
        self, guild: discord.Guild
    ) -> tuple[Optional[discord.TextChannel], bool]:
        """Resolve or automatically create the dedicated event management channel with restricted permissions.

        Returns (channel, created_boolean).
        Restricts access so only Administrators and the Event Management team can view or send messages.
        """
        ch_ref = self.config.channels.event_management_channel
        channel = self._resolve_channel(guild, ch_ref)
        if channel:
            return channel, False

        bot_member = guild.me
        if not bot_member.guild_permissions.manage_channels:
            logger.warning("Bot lacks 'manage_channels' permission to create event management channel.")
            return None, False

        channel_name = str(ch_ref).lower().lstrip("#") if isinstance(ch_ref, str) else "create-event"

        overwrites: Dict[Union[discord.Role, discord.Member], discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(
                read_messages=False,
                view_channel=False,
                send_messages=False,
            ),
            bot_member: discord.PermissionOverwrite(
                read_messages=True,
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                manage_permissions=True,
                embed_links=True,
                attach_files=True,
                read_message_history=True,
            ),
        }

        roles_to_grant: List[Union[str, int]] = (
            list(self.config.roles.admin_roles)
            + list(self.config.roles.organizer_roles)
            + ["Event Management", "Admin", "Administrator"]
        )

        for role_ref in roles_to_grant:
            target_role = None
            if isinstance(role_ref, int) or (isinstance(role_ref, str) and role_ref.isdigit()):
                target_role = guild.get_role(int(role_ref))
            else:
                r_name = str(role_ref).lower()
                target_role = discord.utils.find(lambda r: r.name.lower() == r_name, guild.roles)

            if target_role and target_role not in overwrites:
                overwrites[target_role] = discord.PermissionOverwrite(
                    read_messages=True,
                    view_channel=True,
                    send_messages=True,
                    embed_links=True,
                    attach_files=True,
                    read_message_history=True,
                )

        try:
            new_channel = await guild.create_text_channel(
                name=channel_name,
                overwrites=overwrites,
                topic="Dedicated channel for event creation and planning (Admin & Event Management only)",
            )
            return new_channel, True
        except Exception as e:
            logger.error(f"Failed to auto-create event management channel '{channel_name}': {e}", exc_info=True)
            return None, False

    async def lock_management_channel_permissions(
        self, channel: discord.TextChannel
    ) -> bool:
        """Lock permissions on a channel so only Admin, Event Management, and bot can view/send."""
        guild = channel.guild
        bot_member = guild.me
        if not bot_member.guild_permissions.manage_channels and not bot_member.guild_permissions.manage_permissions:
            return False

        try:
            await channel.set_permissions(
                guild.default_role,
                view_channel=False,
                send_messages=False,
                read_messages=False,
            )
            await channel.set_permissions(
                bot_member,
                view_channel=True,
                send_messages=True,
                read_messages=True,
                embed_links=True,
                attach_files=True,
                read_message_history=True,
            )
            roles_to_grant: List[Union[str, int]] = (
                list(self.config.roles.admin_roles)
                + list(self.config.roles.organizer_roles)
                + ["Event Management", "Admin", "Administrator"]
            )
            for role_ref in roles_to_grant:
                target_role = None
                if isinstance(role_ref, int) or (isinstance(role_ref, str) and role_ref.isdigit()):
                    target_role = guild.get_role(int(role_ref))
                else:
                    r_name = str(role_ref).lower()
                    target_role = discord.utils.find(lambda r: r.name.lower() == r_name, guild.roles)

                if target_role:
                    await channel.set_permissions(
                        target_role,
                        view_channel=True,
                        send_messages=True,
                        read_messages=True,
                        embed_links=True,
                        attach_files=True,
                        read_message_history=True,
                    )
            return True
        except Exception as e:
            logger.warning(f"Failed to lock permissions on channel '{channel.name}': {e}")
            return False

    def build_event_management_panel(self) -> str:
        """Construct full-width Markdown text for the permanent event creation panel.

        Provides comprehensive instructions on how to use the !event commands,
        interactive modal buttons, and workflow details for Admin and Event Management.
        Strictly sized well within Discord's 2,000-character content limit.
        """
        lines = [
            "# 📅 EVENT MANAGEMENT & CREATION PANEL",
            "Restricted to **Administrators** and the **Event Management** team.",
            "",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            "### 🚀 OPTION 1: Interactive Popup Form (Official Calendar)",
            "Click the **📅 Open Event Creation Form** button below.",
            "Enter Title, **Calendar Date (YYYY-MM-DD)**, **Time (HH:MM AM/PM)**, Location, and Description.",
            "Dates are validated against real calendar days and rendered with Discord's dynamic timestamp!",
            "",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            "### ⌨️ OPTION 2: Chat Command Syntax",
            "Create a draft directly in chat using pipe `|` separators:",
            "```",
            "!event create <Title> | <YYYY-MM-DD> | <HH:MM TZ> | <Location> | [Description]",
            "```",
            "*Example:*",
            "`!event create AI Workshop | 2026-11-20 | 06:30 PM UTC | VC #Auditorium | Hands-on PyTorch coding session!`",
            "",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            "### 🛠️ Organizer Command Reference",
            "• **`!event create`** / **`!event_create`** — Open calendar popup form or draft via syntax",
            "• **`!event publish <id>`** / **`!event_publish <id>`** — Broadcast draft to `#events` with live RSVP buttons",
            "• **`!event conclude <id>`** / **`!event_conclude <id>`** — Mark event over, closes RSVPs",
            "• **`!event delete <id>`** / **`!event_delete <id>`** — Delete event message from `#events`",
            "• **`!event manage [id]`** / **`!event_manage [id]`** — Management dashboard (Open Check-In here)",
            "• **`!event cancel <id>`** / **`!event_cancel <id>`** — Cancel event with cancellation badge",
            "• **`!event summary <id>`** — RSVP, check-in attendance, no-shows & feedback",
            "• **`!event open_checkin <id>`** — Open check-in (also on `!event manage` dashboard)",
            "• **`!event checkin <id> <code>`** / **`!event close_checkin <id>`** — Code check-in / close",
            "• **`!event calendar <id>`** — .ics file + Google Calendar link",
            "• **`!event list`** — List all community events & statuses",
            "",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            "⚡ **Click a button below to get started:**",
        ]
        return "\n".join(lines)

    async def post_event_panel(
        self, channel: discord.abc.Messageable
    ) -> discord.Message:
        """Post the permanent event management panel with instructions and interactive buttons."""
        content = self.build_event_management_panel()
        view = EventCreateLaunchView(self)
        if len(content) > 1950:
            cut_idx = content[:1950].rfind("\n")
            if cut_idx > 0:
                content = content[:cut_idx] + "\n\n⚡ **Click a button below to get started:**"
            else:
                content = content[:1950]
        return await channel.send(content=content, view=view)

    async def build_event_detail_embed(self, event: Dict[str, Any]) -> discord.Embed:
        """Construct an overview embed for event management."""
        event_id = event["event_id"]
        rsvps = await self.db.get_event_rsvps_summary(event_id)
        status_badges = {
            "published": "🟢 Published",
            "draft": "🟡 Draft",
            "concluded": "🏁 Concluded",
            "cancelled": "🔴 Cancelled",
            "deleted": "🗑️ Deleted",
        }
        status_text = status_badges.get(event.get("status", ""), event.get("status", "").capitalize())

        embed = discord.Embed(
            title=f"Event #{event_id}: {event['title']}",
            description=event["description"][:1000] if event.get("description") else "No description provided.",
            color=self.config.community.branding.color,
        )
        embed.add_field(name="Status", value=status_text, inline=True)
        embed.add_field(name="📍 Location", value=event["location"], inline=True)
        embed.add_field(name="🕒 Date & Time", value=event["event_time"], inline=False)
        embed.add_field(
            name="📊 RSVPs",
            value=f"**Going:** {len(rsvps['going'])} | **Maybe:** {len(rsvps['maybe'])} | **Can't Attend:** {len(rsvps['cant_attend'])}",
            inline=False,
        )
        embed.set_footer(text=f"Organizer ID: {event['organizer_id']}")
        return embed

    async def conclude_event_action(
        self, guild: discord.Guild, event_id: int
    ) -> Dict[str, Any]:
        """Mark event as concluded, keep announcement in #events as past record, and lock RSVPs."""
        event = await self.db.get_event_for_guild(event_id, guild.id)
        if not event:
            return {"success": False, "error": f"Event #{event_id} not found."}

        await self.db.conclude_event(event_id, guild_id=guild.id)

        # Update announcement card in #events if published
        if event.get("channel_id") and event.get("message_id"):
            ch = guild.get_channel(event["channel_id"])
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(event["message_id"])
                    if msg.embeds:
                        embed = msg.embeds[0]
                        embed.title = f"🏁 [CONCLUDED] {event['title']}"
                        embed.color = 0x747F8D

                        # Update or insert status field
                        status_updated = False
                        for i, f in enumerate(embed.fields):
                            if f.name == "Event Status":
                                embed.set_field_at(
                                    i, name="Event Status", value="🏁 **Concluded** • This event has ended", inline=False
                                )
                                status_updated = True
                                break
                        if not status_updated:
                            embed.insert_field_at(
                                0, name="Event Status", value="🏁 **Concluded** • This event has ended", inline=False
                            )

                        # Remove RSVP view buttons so no further votes can be cast
                        await msg.edit(embed=embed, view=None)
                except Exception as e:
                    logger.warning(f"Could not update concluded event message in #{ch.name}: {e}")

        await self.sync_native_event(guild, event, action="conclude")
        try:
            await self.send_feedback_prompts(guild, event)
        except Exception:
            logger.exception("Feedback prompts failed for event #%s", event_id)
        return {"success": True, "event": event}

    async def delete_event_action(
        self, guild: discord.Guild, event_id: int
    ) -> Dict[str, Any]:
        """Completely remove event from #events channel and archive it."""
        event = await self.db.get_event_for_guild(event_id, guild.id)
        if not event:
            return {"success": False, "error": f"Event #{event_id} not found."}

        if event.get("channel_id") and event.get("message_id"):
            ch = guild.get_channel(event["channel_id"])
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(event["message_id"])
                    await msg.delete()
                except Exception as e:
                    logger.warning(f"Could not delete message for event #{event_id}: {e}")

        await self.sync_native_event(guild, event, action="delete")
        await self.db.delete_event(event_id, guild_id=guild.id)
        return {"success": True, "event": event}

    async def refresh_event_embed(self, message: discord.Message, event_id: int) -> None:
        """Update RSVP counts displayed on an event message."""
        if not message.guild:
            return
        event = await self.db.get_event_for_guild(event_id, message.guild.id)
        if not event or not message.embeds:
            return

        rsvps = await self.db.get_event_rsvps_summary(event_id)
        embed = message.embeds[0]

        # Update or add RSVP field
        rsvp_text = (
            f"**Going ({len(rsvps['going'])}):** {', '.join(rsvps['going'][:8]) if rsvps['going'] else 'None yet'}\n"
            f"**Maybe ({len(rsvps['maybe'])}):** {len(rsvps['maybe'])}\n"
            f"**Can't Attend ({len(rsvps['cant_attend'])}):** {len(rsvps['cant_attend'])}"
        )

        field_idx = None
        for i, f in enumerate(embed.fields):
            if f.name.startswith("RSVP Responses"):
                field_idx = i
                break

        if field_idx is not None:
            embed.set_field_at(field_idx, name="RSVP Responses", value=rsvp_text, inline=False)
        else:
            embed.add_field(name="RSVP Responses", value=rsvp_text, inline=False)

        try:
            await message.edit(embed=embed)
        except Exception:
            pass

    async def handle_question_submission(
        self, interaction: discord.Interaction, event_id: int, question: str
    ) -> None:
        """Process question submitted by member and post it directly on the text channel."""
        guild = interaction.guild
        if not guild:
            return

        event = await self.db.get_event_for_guild(event_id, guild.id)
        if not event:
            await interaction.followup.send(
                "⚠️ That event was not found on this server.", ephemeral=True
            )
            return
        event_title = event["title"]

        q_id = await self.db.add_event_question(
            event_id=event_id,
            user_id=interaction.user.id,
            user_name=str(interaction.user.display_name),
            question=question,
            guild_id=guild.id,
        )

        # 1. Resolve the text channel where the event was published
        events_ch: Optional[discord.TextChannel] = None
        event_msg: Optional[discord.Message] = None

        if event and event.get("channel_id"):
            raw_ch = guild.get_channel(event["channel_id"])
            if isinstance(raw_ch, discord.TextChannel):
                events_ch = raw_ch
                if event.get("message_id"):
                    try:
                        event_msg = await events_ch.fetch_message(event["message_id"])
                    except Exception as e:
                        logger.warning(f"Could not fetch event message {event.get('message_id')}: {e}")

        if not events_ch:
            events_ch = self._resolve_channel(guild, self.config.channels.events_channel)

        if not events_ch and isinstance(interaction.channel, discord.TextChannel):
            events_ch = interaction.channel

        # Format question notification embed
        embed = discord.Embed(
            title=f"❓ Question: {event_title}",
            description=(
                f"**From:** {interaction.user.mention} (`{interaction.user.display_name}`)\n"
                f"**Event:** #{event_id} — {event_title}\n\n"
                f"**Question:**\n> {question}\n\n"
                f"💡 *Organizers can reply to {interaction.user.mention} directly here in this channel, "
                f"or click **Reply via DM** below to answer them privately.*"
            ),
            color=self.config.community.branding.color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text=f"Event ID: {event_id} | Member ID: {interaction.user.id}")

        view = EventQuestionNotifyView(
            self,
            user_id=interaction.user.id,
            user_name=str(interaction.user.display_name),
            event_title=event_title,
            question_id=q_id,
        )

        posted = False
        if events_ch:
            try:
                if event_msg:
                    await event_msg.reply(
                        content=f"📢 **New question for {event_title}** from {interaction.user.mention}:",
                        embed=embed,
                        view=view,
                        mention_author=False,
                    )
                else:
                    await events_ch.send(
                        content=f"📢 **New question for {event_title}** from {interaction.user.mention}:",
                        embed=embed,
                        view=view,
                    )
                posted = True
            except Exception as e:
                logger.error(f"Failed to post question in events channel: {e}", exc_info=True)

        # 2. Also notify separate internal organizer channel if configured and distinct from events_ch
        review_ch = self._resolve_channel(guild, self.config.channels.event_qa_review_channel)
        if review_ch and review_ch != events_ch:
            try:
                await review_ch.send(
                    content=f"📢 **Event Question (Event #{event_id})** from {interaction.user.mention}:",
                    embed=embed,
                    view=EventQuestionNotifyView(
                        self,
                        user_id=interaction.user.id,
                        user_name=str(interaction.user.display_name),
                        event_title=event_title,
                        question_id=q_id,
                    ),
                )
            except Exception as e:
                logger.warning(f"Could not notify organizer review channel: {e}")

        # Send member feedback
        if posted and events_ch:
            await interaction.followup.send(
                f"✅ **Your question about '{event_title}' has been posted in {events_ch.mention}!**\n"
                "An organizer will reply to you on the channel or reach out personally.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"✅ **Your question about '{event_title}' has been received!**\n"
                "An organizer will reply to you personally or in the text channel.",
                ephemeral=True,
            )

    # =========================================================================
    # Phase 3: native Scheduled Events, reminders, check-in, feedback,
    # calendar export. ClubHub RSVP is the source of truth; every mirror /
    # DM side effect is failure-isolated so it can never break publishing,
    # concluding, cancelling or deleting the ClubHub event itself.
    # =========================================================================

    @property
    def ev_cfg(self):  # type: ignore[no-untyped-def]
        return self.config.events

    def event_start(self, event: Dict[str, Any]) -> Optional[datetime]:
        return parse_event_start(event, self.ev_cfg.default_timezone)

    def event_end(self, event: Dict[str, Any]) -> Optional[datetime]:
        return parse_event_end(
            event, self.ev_cfg.default_timezone,
            self.ev_cfg.default_duration_minutes,
        )

    async def _fetch_scheduled_event(
        self, guild: discord.Guild, scheduled_id: Optional[int]
    ) -> Optional[Any]:
        if not scheduled_id:
            return None
        getter = getattr(guild, "get_scheduled_event", None)
        if getter is not None:
            try:
                found = getter(scheduled_id)
            except Exception:
                found = None
            if found is not None:
                return found
        fetcher = getattr(guild, "fetch_scheduled_event", None)
        if fetcher is not None:
            try:
                return await fetcher(scheduled_id)
            except Exception:
                return None
        return None

    async def sync_native_event(
        self, guild: discord.Guild, event: Dict[str, Any],
        action: str = "upsert",
    ) -> bool:
        ok, _warning = await self.sync_native_event_detailed(
            guild, event, action=action)
        return ok

    async def sync_native_event_detailed(
        self, guild: discord.Guild, event: Dict[str, Any],
        action: str = "upsert",
    ) -> Tuple[bool, Optional[str]]:
        """Mirror a ClubHub event to a native Discord Scheduled Event.

        Never raises. Returns (ok, organizer_warning): on skip/failure
        the warning is human-readable so publish can surface it instead
        of failing silently (live-test bug). Location is sent as an
        external location string, so a non-existent voice channel name
        like 'VC #Auditorium' is fine for Discord.
        """
        if not self.ev_cfg.native_scheduled_events:
            return False, ("Native Discord Scheduled Event is disabled in "
                           "config (events.native_scheduled_events).")
        event_id = event["event_id"]
        try:
            existing = await self._fetch_scheduled_event(
                guild, event.get("scheduled_event_id")
            )
            if action in ("cancel", "delete", "conclude"):
                if existing is None:
                    return False, None
                if action == "cancel":
                    try:
                        await existing.cancel(
                            reason=f"ClubHub event #{event_id} cancelled"
                        )
                    except Exception:
                        await existing.delete(
                            reason=f"ClubHub event #{event_id} cancelled"
                        )
                elif action == "conclude":
                    status = getattr(existing, "status", None)
                    if status == discord.EventStatus.active:
                        await existing.end(
                            reason=f"ClubHub event #{event_id} concluded"
                        )
                    else:
                        await existing.delete(
                            reason=f"ClubHub event #{event_id} concluded"
                        )
                    await self.db.set_event_scheduled_id(
                        event_id, None, guild_id=guild.id
                    )
                else:
                    await existing.delete(
                        reason=f"ClubHub event #{event_id} deleted"
                    )
                    await self.db.set_event_scheduled_id(
                        event_id, None, guild_id=guild.id
                    )
                return True, None

            # upsert (publish / re-publish)
            start = self.event_start(event)
            if start is None:
                logger.warning(
                    "Event #%s has no parseable start; skipping native "
                    "Scheduled Event sync.", event_id,
                )
                return False, ("Native Discord Scheduled Event was NOT "
                               "created: the event start time could not "
                               "be parsed.")
            if start <= datetime.now(timezone.utc):
                logger.warning(
                    "Event #%s starts in the past; Discord will not accept "
                    "a Scheduled Event for it.", event_id,
                )
                return False, ("Native Discord Scheduled Event was NOT "
                               "created: the start time is in the past.")
            end = self.event_end(event) or (
                start + timedelta(minutes=self.ev_cfg.default_duration_minutes)
            )
            if end <= start:
                end = start + timedelta(
                    minutes=self.ev_cfg.default_duration_minutes
                )
            kwargs: Dict[str, Any] = {
                "name": str(event["title"])[:100],
                "description": str(event.get("description") or "")[:1000],
                "start_time": start,
                "end_time": end,
                "location": str(event.get("location") or "TBA")[:100],
            }
            if existing is not None:
                await existing.edit(
                    reason=f"ClubHub event #{event_id} updated", **kwargs
                )
                return True, None
            created = await guild.create_scheduled_event(
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
                reason=f"ClubHub event #{event_id} published",
                **kwargs,
            )
            await self.db.set_event_scheduled_id(
                event_id, created.id, guild_id=guild.id
            )
            return True, None
        except Exception as e:
            logger.warning(
                "Native Scheduled Event sync (%s) failed for event #%s: %s "
                "(bot needs the Manage Events permission)",
                action, event_id, e,
            )
            return False, ("Native Discord Scheduled Event sync failed "
                           f"({type(e).__name__}: {e}). The ClubHub event "
                           "is published, but it will not appear in "
                           "Discord's Events tab — check the bot has the "
                           "Manage Events permission.")

    async def cancel_event_action(
        self, guild: discord.Guild, event_id: int
    ) -> Dict[str, Any]:
        """Cancel an event everywhere (card, DB, native mirror)."""
        event = await self.db.get_event_for_guild(event_id, guild.id)
        if not event:
            return {"success": False, "error": f"Event #{event_id} not found."}
        await self.db.cancel_event(event_id, guild_id=guild.id)
        if event.get("channel_id") and event.get("message_id"):
            ch = guild.get_channel(event["channel_id"])
            if isinstance(ch, discord.TextChannel):
                try:
                    msg = await ch.fetch_message(event["message_id"])
                    if msg.embeds:
                        embed = msg.embeds[0]
                        embed.title = f"🛑 [CANCELLED] {event['title']}"
                        embed.color = self.config.community.branding.error_color
                        await msg.edit(embed=embed, view=None)
                except Exception:
                    pass
        await self.sync_native_event(guild, event, action="cancel")
        return {"success": True, "event": event}

    # -- reminders -----------------------------------------------------------

    def due_reminder_leads(
        self, event: Dict[str, Any], now: datetime
    ) -> List[int]:
        """Lead times due right now. Only the most imminent due lead is
        returned for sending; larger due leads are returned too so the
        caller can claim-and-skip them (an event published 30 min before
        start must not trigger both the 24h and 1h DMs)."""
        if event.get("status") != "published":
            return []
        start = self.event_start(event)
        if start is None or now >= start:
            return []
        due = [
            lead for lead in self.ev_cfg.reminder_lead_times_minutes
            if start - timedelta(minutes=lead) <= now
        ]
        return sorted(due, reverse=True)

    async def _dm_user(self, user_id: int, **kwargs: Any) -> bool:
        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except Exception:
                return False
        try:
            await user.send(**kwargs)
            return True
        except Exception as e:
            logger.info("Could not DM user %s: %s", user_id, e)
            return False

    async def process_event_reminders(
        self, now: Optional[datetime] = None
    ) -> int:
        """Send due pre-event DM reminders. Returns DMs sent."""
        if not self.ev_cfg.reminders_enabled:
            return 0
        now = now or datetime.now(timezone.utc)
        sent = 0
        responses: Tuple[str, ...] = (
            ("going", "maybe") if self.ev_cfg.remind_maybe_rsvps
            else ("going",)
        )
        for event in await self.db.get_published_events():
            leads = self.due_reminder_leads(event, now)
            if not leads:
                continue
            send_lead, skip_leads = leads[-1], leads[:-1]
            recipients = await self.db.get_event_rsvp_users(
                event["event_id"], responses
            )
            start = self.event_start(event)
            for recipient in recipients:
                user_id = recipient["user_id"]
                for lead in skip_leads:
                    if await self.db.claim_event_reminder(
                        event["event_id"], user_id, lead
                    ):
                        await self.db.finish_event_reminder(
                            event["event_id"], user_id, lead, "skipped"
                        )
                if not await self.db.claim_event_reminder(
                    event["event_id"], user_id, send_lead
                ):
                    continue
                when = (
                    f"<t:{int(start.timestamp())}:R>" if start else "soon"
                )
                checkin_note = (
                    "\n✅ Check in at the event with the **Check In** button "
                    "on the event card or the code word the organizer "
                    "announces."
                    if self.ev_cfg.checkin_enabled else ""
                )
                embed = discord.Embed(
                    title=f"⏰ Reminder: {event['title']}",
                    description=(
                        f"Starts {when} ({event['event_time']})\n"
                        f"📍 {event['location']}{checkin_note}"
                    ),
                    color=self.config.community.branding.color,
                )
                embed.set_footer(text=f"Event ID: {event['event_id']}")
                ok = await self._dm_user(user_id, embed=embed)
                await self.db.finish_event_reminder(
                    event["event_id"], user_id, send_lead,
                    "sent" if ok else "failed",
                )
                sent += 1 if ok else 0
        return sent

    # -- check-in ------------------------------------------------------------

    async def open_checkin(
        self, guild: discord.Guild, event_id: int,
        code: Optional[str] = None,
    ) -> Dict[str, Any]:
        event = await self.db.get_event_for_guild(event_id, guild.id)
        if not event:
            return {"success": False, "error": f"Event #{event_id} not found."}
        if event.get("status") != "published":
            return {
                "success": False,
                "error": "Check-in can only open for a published event.",
            }
        if self.ev_cfg.checkin_code_enabled and not code:
            alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
            code = "".join(secrets.choice(alphabet) for _ in range(5))
        opened = await self.db.open_event_checkin(
            event_id, code.upper() if code else None, guild_id=guild.id
        )
        if not opened:
            return {"success": False, "error": "Could not open check-in."}
        return {"success": True, "code": code.upper() if code else None}

    def checkin_window_state(
        self, event: Dict[str, Any], now: datetime
    ) -> Tuple[bool, bool, str]:
        """(allowed, is_late, reason) from the configured time window."""
        start = self.event_start(event)
        if start is None:
            return True, False, ""
        opens = start - timedelta(
            minutes=self.ev_cfg.checkin_opens_minutes_before
        )
        if now < opens:
            return False, False, (
                f"Check-in opens <t:{int(opens.timestamp())}:R>."
            )
        closes = start + timedelta(
            minutes=self.ev_cfg.checkin_closes_minutes_after_start
        )
        late = now > start + timedelta(minutes=self.ev_cfg.late_after_minutes)
        if now > closes:
            return False, late, "Check-in has closed for this event."
        if late and not self.ev_cfg.allow_late_checkin:
            return False, late, "Late check-in is not allowed for this event."
        return True, late, ""

    async def attempt_checkin(
        self, guild: discord.Guild, user: Any, event_id: int,
        method: str, code: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        now = now or datetime.now(timezone.utc)
        if not self.ev_cfg.checkin_enabled:
            return False, "Check-in is disabled."
        if method == "button" and not self.ev_cfg.checkin_button_enabled:
            return False, "Button check-in is disabled; use the code word."
        if method == "code" and not self.ev_cfg.checkin_code_enabled:
            return False, "Code check-in is disabled; use the Check In button."
        event = await self.db.get_event_for_guild(event_id, guild.id)
        if not event:
            return False, "Event not found on this server."
        if event.get("status") != "published":
            return False, "Check-in is only open for published events."
        if not event.get("checkin_opened_at"):
            return False, ("The organizer has not opened check-in yet. Organizers: "
                           f"open it from `!event manage {event_id}` (Open Check-In button) "
                           f"or `!event open_checkin {event_id}`.")
        if event.get("checkin_closed_at"):
            return False, "Check-in has been closed by the organizer."
        if method == "code":
            expected = str(event.get("checkin_code") or "").upper()
            if not expected or (code or "").strip().upper() != expected:
                return False, "That code word does not match this event."
        allowed, late, reason = self.checkin_window_state(event, now)
        if not allowed:
            return False, reason
        inserted = await self.db.record_attendance(
            event_id, user.id, str(user.display_name), method,
            late=late, guild_id=guild.id,
        )
        if not inserted:
            return False, "You are already checked in ✅"
        return True, (
            f"Checked in to **{event['title']}**"
            + (" (marked late)" if late else "") + " ✅"
        )

    # -- feedback ------------------------------------------------------------

    async def send_feedback_prompts(
        self, guild: discord.Guild, event: Dict[str, Any]
    ) -> int:
        """DM attendees a feedback prompt once. Returns prompts sent."""
        if not self.ev_cfg.feedback_enabled:
            return 0
        claimed = await self.db.mark_event_feedback_prompted(
            event["event_id"], guild_id=guild.id
        )
        if not claimed:
            return 0
        attendance = await self.db.get_event_attendance(event["event_id"])
        if attendance:
            user_ids = [row["user_id"] for row in attendance]
        else:
            going = await self.db.get_event_rsvp_users(
                event["event_id"], ("going",)
            )
            user_ids = [row["user_id"] for row in going]
        sent = 0
        for user_id in user_ids:
            if not await self.db.claim_feedback_prompt(
                event["event_id"], user_id
            ):
                continue
            embed = discord.Embed(
                title=f"⭐ How was {event['title']}?",
                description=(
                    "Tap a star rating below, and add a comment if you "
                    "like. You can change your answer while the feedback "
                    f"window is open ({self.ev_cfg.feedback_window_days} "
                    "days)."
                    + (
                        "\nComments are shown to organizers without your name."
                        if self.ev_cfg.feedback_anonymous_comments else ""
                    )
                ),
                color=self.config.community.branding.color,
            )
            embed.set_footer(text=f"Event ID: {event['event_id']}")
            ok = await self._dm_user(
                user_id, embed=embed, view=EventFeedbackView(self, event["event_id"])
            )
            sent += 1 if ok else 0
        return sent

    def feedback_window_open(
        self, event: Dict[str, Any], now: Optional[datetime] = None
    ) -> bool:
        now = now or datetime.now(timezone.utc)
        prompted = event.get("feedback_prompted_at")
        if not prompted:
            return True
        try:
            opened = datetime.fromisoformat(str(prompted))
        except ValueError:
            return True
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        return now <= opened + timedelta(days=self.ev_cfg.feedback_window_days)

    async def submit_feedback(
        self, guild_id: int, user: Any, event_id: int,
        rating: Optional[int] = None, comment: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> Tuple[bool, str]:
        if not self.ev_cfg.feedback_enabled:
            return False, "Feedback is disabled."
        if rating is not None and not 1 <= rating <= 5:
            return False, "Rating must be between 1 and 5."
        event = await self.db.get_event_for_guild(event_id, guild_id)
        if not event:
            return False, "Event not found on this server."
        if event.get("status") != "concluded":
            return False, "Feedback opens after the event concludes."
        if not self.feedback_window_open(event, now):
            return False, "The feedback window for this event has closed."
        await self.db.upsert_event_feedback(
            event_id, user.id, str(user.display_name),
            rating=rating, comment=comment,
        )
        return True, "Thanks! Your feedback was saved ⭐"

    async def process_feedback_reminders(
        self, now: Optional[datetime] = None
    ) -> int:
        """One gentle nudge (config-off by default) to non-responders."""
        if not (self.ev_cfg.feedback_enabled
                and self.ev_cfg.feedback_reminder_enabled):
            return 0
        now = now or datetime.now(timezone.utc)
        sent = 0
        for event in await self.db.get_concluded_events_for_feedback():
            if not self.feedback_window_open(event, now):
                continue
            responded = {
                row["user_id"]
                for row in await self.db.get_event_feedback(event["event_id"])
            }
            for prompt in await self.db.get_feedback_prompts(event["event_id"]):
                if prompt["user_id"] in responded or prompt.get("reminded_at"):
                    continue
                try:
                    prompted = datetime.fromisoformat(str(prompt["prompted_at"]))
                except ValueError:
                    continue
                if prompted.tzinfo is None:
                    prompted = prompted.replace(tzinfo=timezone.utc)
                if now < prompted + timedelta(days=2):
                    continue
                await self.db.mark_feedback_reminded(
                    event["event_id"], prompt["user_id"]
                )
                embed = discord.Embed(
                    title=f"⭐ Still time to rate {event['title']}",
                    description="Tap a star below — it takes two seconds.",
                    color=self.config.community.branding.color,
                )
                embed.set_footer(text=f"Event ID: {event['event_id']}")
                ok = await self._dm_user(
                    prompt["user_id"], embed=embed,
                    view=EventFeedbackView(self, event["event_id"]),
                )
                sent += 1 if ok else 0
        return sent

    # -- summaries / calendar --------------------------------------------------

    async def build_event_summary_embed(
        self, event: Dict[str, Any],
        guild: Optional[discord.Guild] = None,
    ) -> discord.Embed:
        event_id = event["event_id"]
        rsvps = await self.db.get_event_rsvps_summary(event_id)
        attendance = await self.db.get_event_attendance(event_id)
        feedback = await self.db.get_event_feedback(event_id)
        embed = discord.Embed(
            title=f"Event Summary: {event['title']} (#{event_id})",
            description=(
                f"Status: **{event.get('status', 'unknown').capitalize()}**"
                f" | 🕒 {event['event_time']}\n📍 {event['location']}"
            ),
            color=self.config.community.branding.color,
        )
        for label, key in (("Going", "going"), ("Maybe", "maybe"),
                           ("Can't Attend", "cant_attend")):
            names = rsvps[key]
            embed.add_field(
                name=f"{label} ({len(names)})",
                value=("\n".join(f"• {u}" for u in names[:20])
                       if names else "None"),
                inline=False,
            )
        if guild is not None and event.get("scheduled_event_id"):
            scheduled = guild.get_scheduled_event(
                event["scheduled_event_id"]
            ) if hasattr(guild, "get_scheduled_event") else None
            count = getattr(scheduled, "user_count", None)
            if count is not None:
                embed.add_field(
                    name="Discord Scheduled Event",
                    value=f"Interested: {count} (ClubHub RSVP stays "
                          "the source of truth)",
                    inline=False,
                )
        going_users = await self.db.get_event_rsvp_users(event_id, ("going",))
        attended_ids = {row["user_id"] for row in attendance}
        no_shows = [r["user_name"] for r in going_users
                    if r["user_id"] not in attended_ids]
        embed.add_field(
            name=f"Checked In ({len(attendance)})",
            value=(
                "\n".join(
                    f"• {row['user_name']}"
                    + (" (late)" if row.get("late") else "")
                    for row in attendance[:20]
                ) if attendance else "No check-ins recorded"
            ),
            inline=False,
        )
        if attendance or going_users:
            embed.add_field(
                name=f"No-shows ({len(no_shows)})",
                value=("\n".join(f"• {u}" for u in no_shows[:20])
                       if no_shows else "None 🎉"),
                inline=False,
            )
        ratings = [r["rating"] for r in feedback if r.get("rating")]
        prompts = await self.db.get_feedback_prompts(event_id)
        if feedback or prompts:
            average = (
                f"{sum(ratings) / len(ratings):.2f} ⭐"
                if ratings else "no ratings yet"
            )
            rate = (
                f"{len(feedback)}/{len(prompts)} prompted"
                if prompts else f"{len(feedback)} responses"
            )
            comments = []
            for row in feedback:
                if row.get("comment"):
                    who = (
                        "" if self.ev_cfg.feedback_anonymous_comments
                        else f"{row['user_name']}: "
                    )
                    stars = f"{row['rating']}⭐ " if row.get("rating") else ""
                    comments.append(f"• {stars}{who}{row['comment']}")
            embed.add_field(
                name="Feedback",
                value=(
                    f"Average: **{average}** | Responses: {rate}\n"
                    + ("\n".join(comments[:15]) if comments
                       else "No comments")
                )[:1024],
                inline=False,
            )
        return embed

    def calendar_payload(
        self, event: Dict[str, Any]
    ) -> Tuple[Optional[str], Optional[str]]:
        """(.ics text, Google Calendar URL); either may be None."""
        if not self.ev_cfg.calendar_enabled:
            return None, None
        ics = build_ics(
            event, self.ev_cfg.default_timezone,
            self.ev_cfg.default_duration_minutes,
        )
        url = google_calendar_url(
            event, self.ev_cfg.default_timezone,
            self.ev_cfg.default_duration_minutes,
        )
        return ics, url

    @tasks.loop(minutes=5)
    async def event_worker(self) -> None:
        try:
            await self.process_event_reminders()
            await self.process_feedback_reminders()
        except Exception:
            logger.exception("Event reminder/feedback worker failed")

    @event_worker.before_loop
    async def before_event_worker(self) -> None:
        await self.bot.wait_until_ready()


    # =========================================================================
    # Organizer Commands
    # =========================================================================

    async def publish_event_to_channel(
        self, guild: discord.Guild, event_id: int
    ) -> Dict[str, Any]:
        """Publish an event draft to the community events channel with interactive RSVP controls."""
        event = await self.db.get_event_for_guild(event_id, guild.id)
        if not event:
            return {"success": False, "error": f"Event #{event_id} not found."}

        events_ch = self._resolve_channel(guild, self.config.channels.events_channel)
        if not events_ch:
            return {
                "success": False,
                "error": f"Configured events channel '{self.config.channels.events_channel}' not found.",
            }

        embed = discord.Embed(
            title=f"📅 {event['title']}",
            description=event["description"],
            color=self.config.community.branding.color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="🕒 Date & Time", value=event["event_time"], inline=True)
        embed.add_field(name="📍 Location", value=event["location"], inline=True)
        embed.add_field(name="Organizer", value=f"<@{event['organizer_id']}>", inline=True)
        embed.add_field(
            name="RSVP Responses",
            value="*No RSVPs yet. Click below to participate!*",
            inline=False,
        )
        _ics, gcal_url = self.calendar_payload(event)
        if gcal_url:
            embed.add_field(
                name="🗓️ Add to Calendar",
                value=f"[Google Calendar]({gcal_url}) or tap **Add to Calendar** below for an .ics file.",
                inline=False,
            )
        embed.set_footer(text=f"Event ID: {event_id} | RSVP Status: Active")

        view = EventRsvpView(self, event_id)
        msg = await events_ch.send(embed=embed, view=view)

        await self.db.publish_event(event_id, channel_id=events_ch.id, message_id=msg.id, guild_id=guild.id)
        published = await self.db.get_event_for_guild(event_id, guild.id) or event
        native_ok, native_warning = await self.sync_native_event_detailed(
            guild, published, action="upsert")
        if native_warning:
            logger.warning("Event #%s publish native sync: %s",
                           event_id, native_warning)
        return {
            "success": True,
            "channel_mention": events_ch.mention,
            "message_id": msg.id,
            "channel_id": events_ch.id,
            "native_scheduled_event": native_ok,
            "native_warning": native_warning,
        }

    # =========================================================================
    # Organizer Commands
    # =========================================================================

    @commands.group(name="event", invoke_without_command=True)
    async def event_group(self, ctx: commands.Context) -> None:
        """Event coordination commands."""
        await ctx.send(
            "📅 **ClubHub Events Subsystem (Admin & Event Management)**:\n"
            "• `!post_event_panel` - Deploy the permanent event creation panel with instructions\n"
            "• `!setup_event_channel` - Create and lock dedicated #create-event channel\n"
            "• `!event create` - Open interactive popup form to plan an event draft\n"
            "• `!event create <Title> | <YYYY-MM-DD> | <HH:MM TZ> | <Location> | [Description]` - Create draft via chat\n"
            "• `!event publish <id>` - Broadcast a draft event to the events channel\n"
            "• `!event manage [id]` - Management dashboard (Open Check-In, conclude, cancel, delete)\n"
            "• `!event open_checkin <id> [code]` - Open attendance check-in (button + code word)\n"
            "• `!event checkin <id> <code>` - Check in with the code word\n"
            "• `!event close_checkin <id>` - Close check-in\n"
            "• `!event list` - View current and scheduled events\n"
            "• `!event summary <id>` - RSVP, attendance, no-shows & feedback\n"
            "• `!event calendar <id>` - .ics file + Google Calendar link\n"
            "• `!event conclude <id>` / `!event cancel <id>` / `!event delete <id>`\n\n"
            "*Slash commands:* `/event_create`, `/event_publish`, `/event_manage`, "
            "`/event_open_checkin`, `/event_checkin`, `/event_summary`, `/post_event_panel`"
        )

    @event_group.command(name="post_panel")
    async def event_post_panel_subcmd(
        self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None
    ) -> None:
        """Deploy the permanent event creation panel."""
        await self.post_event_panel_cmd(ctx, channel=channel)

    @event_group.command(name="setup_channel")
    async def event_setup_channel_subcmd(
        self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None
    ) -> None:
        """Create and configure the dedicated event management channel."""
        await self.setup_event_channel_cmd(ctx, channel=channel)

    @event_group.command(name="create")
    async def create_event_cmd(self, ctx: commands.Context, *, details: Optional[str] = None) -> None:
        """Create a new event draft via interactive form or piped arguments."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may create community events.")
            return

        if not details:
            embed = discord.Embed(
                title="📅 Community Event Planner",
                description=(
                    "Click the button below to open the interactive event creation form,\n"
                    "or run `/event_create` directly in chat.\n\n"
                    "**Quick Chat Shortcut:**\n"
                    "`!event create Title | Date & Time | Location | Description`"
                ),
                color=self.config.community.branding.color,
            )
            view = EventCreateLaunchView(self)
            await ctx.send(embed=embed, view=view)
            return

        parts = [p.strip() for p in details.split("|")]
        unix_ts = None
        if len(parts) >= 5:
            title = parts[0]
            date_str = parts[1]
            time_str = parts[2]
            location = parts[3]
            desc = parts[4] if parts[4] else "Join us for this community event!"
            is_valid, formatted_time, unix_ts, err_msg = parse_and_validate_calendar_event(
                date_str, time_str,
                default_tz=self.config.events.default_timezone,
            )
            if not is_valid:
                await ctx.send(err_msg or "⚠️ Invalid date/time format.")
                return
            event_time = formatted_time
        elif len(parts) >= 3:
            title = parts[0]
            date_time_raw = parts[1]
            location = parts[2]
            desc = parts[3] if len(parts) > 3 else "Join us for this community event!"
            dt_parts = date_time_raw.split(maxsplit=1)
            unix_ts = None
            if len(dt_parts) == 2:
                is_valid, formatted_time, unix_ts, _ = parse_and_validate_calendar_event(
                    dt_parts[0], dt_parts[1],
                    default_tz=self.config.events.default_timezone,
                )
                event_time = formatted_time if is_valid else date_time_raw
            else:
                event_time = date_time_raw
        else:
            await ctx.send(
                "⚠️ **Format:** `!event create Title | YYYY-MM-DD | HH:MM TZ | Location | [Optional Description]`\n"
                "Or simply type `!event create` without arguments to use the official calendar popup form."
            )
            return

        assert ctx.guild is not None
        event_id = await self.db.create_event(
            guild_id=ctx.guild.id,
            organizer_id=ctx.author.id,
            organizer_name=str(ctx.author.display_name),
            title=title,
            description=desc,
            event_time=event_time,
            location=location,
            audience="public",
            status="draft",
            starts_at=(
                datetime.fromtimestamp(unix_ts, tz=timezone.utc).isoformat()
                if unix_ts else None
            ),
        )

        embed = discord.Embed(
            title=f"Draft Event #{event_id}: {title}",
            description=desc,
            color=self.config.community.branding.color,
        )
        embed.add_field(name="🕒 Date & Time", value=event_time, inline=False)
        embed.add_field(name="📍 Location", value=location, inline=True)
        embed.set_footer(text=f"Event ID: {event_id} | Status: Draft")

        view = DraftPublishView(self, event_id)
        await ctx.send(
            f"✅ **Event draft #{event_id} created!**\nClick below or run `!event publish {event_id}` to post it to the events channel.",
            embed=embed,
            view=view,
        )

    @event_group.command(name="publish")
    async def publish_event_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Publish a draft event to the community events channel."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may publish community events.")
            return

        assert ctx.guild is not None
        result = await self.publish_event_to_channel(ctx.guild, event_id)
        if result["success"]:
            warning = result.get("native_warning")
            await ctx.send(f"✅ Event #{event_id} published to {result['channel_mention']}!"
                           + (f"\n⚠️ {warning}" if warning else ""))
        else:
            await ctx.send(f"⚠️ {result['error']}")

    @event_group.command(name="conclude")
    async def conclude_event_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Mark an event as concluded (keeps announcement in #events with final attendance, closes RSVPs)."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may conclude events.")
            return

        assert ctx.guild is not None
        result = await self.conclude_event_action(ctx.guild, event_id)
        if result["success"]:
            await ctx.send(
                f"🏁 **Event #{event_id} has been marked as CONCLUDED.**\n"
                f"The announcement message remains in the events channel with final attendance, and RSVPs are closed."
            )
        else:
            await ctx.send(f"⚠️ {result['error']}")

    @event_group.command(name="delete", aliases=["remove"])
    async def delete_event_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Completely delete/remove an event announcement from #events and archive it."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may delete events.")
            return

        assert ctx.guild is not None
        result = await self.delete_event_action(ctx.guild, event_id)
        if result["success"]:
            await ctx.send(
                f"🗑️ **Event #{event_id} has been completely removed.**\n"
                f"The announcement message was deleted from the events channel."
            )
        else:
            await ctx.send(f"⚠️ {result['error']}")

    @event_group.command(name="manage")
    async def manage_event_cmd(self, ctx: commands.Context, event_id: Optional[int] = None) -> None:
        """Open event management controls (conclude, remove, or cancel)."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may manage events.")
            return

        assert ctx.guild is not None
        if event_id is not None:
            event = await self.db.get_event_for_guild(event_id, ctx.guild.id)
            if not event:
                await ctx.send(f"⚠️ Event #{event_id} not found.")
                return
            embed = await self.build_event_detail_embed(event)
            view = EventDetailManageView(self, event_id, checkin_open=bool(event.get("checkin_opened_at")) and not event.get("checkin_closed_at"))
            await ctx.send(
                f"🛠️ **Managing Event #{event_id}** — Choose an action below:",
                embed=embed,
                view=view,
            )
            return

        events = await self.db.get_events_for_guild(ctx.guild.id)
        if not events:
            await ctx.send("📅 No active events found on this server. Use `!event create` to plan one!")
            return

        view = EventManagerDashboardView(self, events)
        await ctx.send(
            "⚙️ **Event Management Dashboard**\nSelect an event from the dropdown below to conclude it or remove it from the channel:",
            view=view,
        )

    @event_group.command(name="cancel")
    async def cancel_event_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Cancel an event."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may cancel community events.")
            return

        if not ctx.guild:
            await ctx.send("This command can only be used in a server.")
            return
        event = await self.db.get_event_for_guild(event_id, ctx.guild.id)
        if not event:
            await ctx.send(f"Event #{event_id} not found.")
            return

        await self.cancel_event_action(ctx.guild, event_id)

        await ctx.send(f"🛑 Event #{event_id} (`{event['title']}`) has been cancelled.")

    @event_group.command(name="list")
    async def list_events_cmd(self, ctx: commands.Context) -> None:
        """List community events."""
        assert ctx.guild is not None
        events = await self.db.get_events_for_guild(ctx.guild.id)
        if not events:
            await ctx.send("📅 No events found on this server. Use `!event create` to plan one!")
            return

        embed = discord.Embed(
            title=f"Community Events ({ctx.guild.name})",
            color=self.config.community.branding.color,
        )
        lines = []
        for e in events[:15]:
            status_badge = {
                "published": "🟢 Published",
                "draft": "🟡 Draft",
                "concluded": "🏁 Concluded",
                "cancelled": "🔴 Cancelled",
            }.get(e.get("status", ""), e.get("status", ""))
            lines.append(
                f"**#{e['event_id']} {e['title']}** — {status_badge}\n"
                f"🕒 {e['event_time']} | 📍 {e['location']}"
            )

        embed.description = "\n\n".join(lines)
        await ctx.send(embed=embed)

    @event_group.command(name="summary")
    async def summary_event_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Show full RSVP breakdown for an event."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may view event summaries.")
            return

        if not ctx.guild:
            await ctx.send("This command can only be used in a server.")
            return
        event = await self.db.get_event_for_guild(event_id, ctx.guild.id)
        if not event:
            await ctx.send(f"Event #{event_id} not found.")
            return

        await ctx.send(embed=await self.build_event_summary_embed(event, ctx.guild))

    @commands.command(name="post_event_panel")
    async def post_event_panel_cmd(
        self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None
    ) -> None:
        """Post the permanent Event Management Panel with instructions and creation button."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may deploy the event panel.")
            return

        assert ctx.guild is not None
        target_ch = channel
        if not target_ch:
            target_ch, created = await self.setup_or_get_management_channel(ctx.guild)
            if created and target_ch:
                await ctx.send(f"📁 Created dedicated channel {target_ch.mention} with restricted permissions (Admin & Event Management only)!")

        if not target_ch:
            target_ch = ctx.channel

        await self.post_event_panel(target_ch)
        if target_ch != ctx.channel:
            await ctx.send(f"✅ Event creation panel successfully deployed in {target_ch.mention}!")

    @commands.command(name="setup_event_channel")
    async def setup_event_channel_cmd(
        self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None
    ) -> None:
        """Create or configure the dedicated event channel restricted to Admin & Event Management."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only Administrators and the Event Management team may configure the event channel.")
            return

        assert ctx.guild is not None
        if channel:
            target_ch = channel
            await self.lock_management_channel_permissions(target_ch)
            await ctx.send(f"🔒 Permissions locked for {target_ch.mention}: visible only to Admin and Event Management.")
        else:
            target_ch, created = await self.setup_or_get_management_channel(ctx.guild)
            if not target_ch:
                await ctx.send("⚠️ Could not create or find the event channel. Please check bot permissions.")
                return
            if not created:
                await self.lock_management_channel_permissions(target_ch)
                await ctx.send(f"🔒 Channel {target_ch.mention} found and permissions locked (Admin & Event Management only).")
            else:
                await ctx.send(f"📁 Created channel {target_ch.mention} with restricted permissions (Admin & Event Management only)!")

        await self.post_event_panel(target_ch)
        await ctx.send(f"✅ Event creation panel deployed in {target_ch.mention}!")

    # Standalone command shortcuts (!event_create, !event_publish, etc.)
    @commands.command(name="event_create")
    async def event_create_standalone_cmd(
        self, ctx: commands.Context, *, details: Optional[str] = None
    ) -> None:
        """Create a new event draft (standalone shortcut for !event create)."""
        await self.create_event_cmd(ctx, details=details)

    @commands.command(name="event_publish")
    async def event_publish_standalone_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Publish a draft event (standalone shortcut for !event publish)."""
        await self.publish_event_cmd(ctx, event_id=event_id)

    @commands.command(name="event_summary")
    async def event_summary_standalone_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """View event RSVP summary (standalone shortcut for !event summary)."""
        await self.summary_event_cmd(ctx, event_id=event_id)

    @commands.command(name="event_list")
    async def event_list_standalone_cmd(self, ctx: commands.Context) -> None:
        """List community events (standalone shortcut for !event list)."""
        await self.list_events_cmd(ctx)

    @commands.command(name="event_cancel")
    async def event_cancel_standalone_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Cancel an event (standalone shortcut for !event cancel)."""
        await self.cancel_event_cmd(ctx, event_id=event_id)

    @commands.command(name="event_conclude")
    async def event_conclude_standalone_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Mark an event as concluded (standalone shortcut for !event conclude)."""
        await self.conclude_event_cmd(ctx, event_id=event_id)

    @commands.command(name="event_delete", aliases=["event_remove"])
    async def event_delete_standalone_cmd(self, ctx: commands.Context, event_id: int) -> None:
        """Completely delete/remove an event (standalone shortcut for !event delete)."""
        await self.delete_event_cmd(ctx, event_id=event_id)

    @commands.command(name="event_manage")
    async def event_manage_standalone_cmd(
        self, ctx: commands.Context, event_id: Optional[int] = None
    ) -> None:
        """Open event management controls (standalone shortcut for !event manage)."""
        await self.manage_event_cmd(ctx, event_id=event_id)

    # =========================================================================
    # Slash Commands
    # =========================================================================

    @app_commands.command(
        name="post_event_panel",
        description="Deploy the event creation panel to the dedicated management channel",
    )
    async def post_event_panel_slash(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        """Slash command to deploy the event creation panel."""
        if not self.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may deploy the event panel.",
                ephemeral=True,
            )
            return

        assert interaction.guild is not None
        await interaction.response.defer(ephemeral=True)

        target_ch = channel
        if not target_ch:
            target_ch, _ = await self.setup_or_get_management_channel(interaction.guild)

        if not target_ch:
            target_ch = interaction.channel if isinstance(interaction.channel, discord.TextChannel) else None

        if not target_ch:
            await interaction.followup.send("⚠️ Could not find a valid text channel for the panel.", ephemeral=True)
            return

        await self.post_event_panel(target_ch)
        await interaction.followup.send(
            f"✅ Event creation panel deployed in {target_ch.mention}!", ephemeral=True
        )

    @app_commands.command(
        name="event_create",
        description="Open form to plan a new community event",
    )
    async def event_create_slash(self, interaction: discord.Interaction) -> None:
        """Interactive modal to create a new event draft."""
        if not self.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may create community events.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(EventCreateModal(self))

    @app_commands.command(
        name="event_publish",
        description="Publish a draft event to the community events channel",
    )
    @app_commands.describe(event_id="Numeric ID of the event draft to broadcast")
    async def event_publish_slash(self, interaction: discord.Interaction, event_id: int) -> None:
        if not self.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may publish events.", ephemeral=True
            )
            return

        assert interaction.guild is not None
        result = await self.publish_event_to_channel(interaction.guild, event_id)
        if result["success"]:
            warning = result.get("native_warning")
            await interaction.response.send_message(
                f"✅ Event #{event_id} published to {result['channel_mention']}!"
                + (f"\n⚠️ {warning}" if warning else ""),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"⚠️ {result['error']}", ephemeral=True
            )

    @app_commands.command(
        name="event_conclude",
        description="Mark an event as concluded (keeps announcement in #events, closes RSVPs)",
    )
    @app_commands.describe(event_id="Numeric ID of the completed event")
    async def event_conclude_slash(self, interaction: discord.Interaction, event_id: int) -> None:
        if not self.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may conclude events.", ephemeral=True
            )
            return

        assert interaction.guild is not None
        result = await self.conclude_event_action(interaction.guild, event_id)
        if result["success"]:
            await interaction.response.send_message(
                f"🏁 **Event #{event_id} has been marked as CONCLUDED.**\n"
                f"The announcement remains in the events channel with final attendance, and RSVPs are closed.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(f"⚠️ {result['error']}", ephemeral=True)

    @app_commands.command(
        name="event_delete",
        description="Completely remove an event announcement from the events channel and archive it",
    )
    @app_commands.describe(event_id="Numeric ID of the event to delete")
    async def event_delete_slash(self, interaction: discord.Interaction, event_id: int) -> None:
        if not self.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may delete events.", ephemeral=True
            )
            return

        assert interaction.guild is not None
        result = await self.delete_event_action(interaction.guild, event_id)
        if result["success"]:
            await interaction.response.send_message(
                f"🗑️ **Event #{event_id} has been completely removed.**\n"
                f"The announcement was deleted from the events channel.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(f"⚠️ {result['error']}", ephemeral=True)

    @app_commands.command(
        name="event_manage",
        description="Open interactive controls to conclude, delete, or cancel an event",
    )
    @app_commands.describe(event_id="Optional numeric ID of a specific event")
    async def event_manage_slash(
        self, interaction: discord.Interaction, event_id: Optional[int] = None
    ) -> None:
        if not self.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may manage events.", ephemeral=True
            )
            return

        assert interaction.guild is not None
        if event_id is not None:
            event = await self.db.get_event_for_guild(event_id, interaction.guild.id)
            if not event:
                await interaction.response.send_message(f"⚠️ Event #{event_id} not found.", ephemeral=True)
                return
            embed = await self.build_event_detail_embed(event)
            view = EventDetailManageView(self, event_id, checkin_open=bool(event.get("checkin_opened_at")) and not event.get("checkin_closed_at"))
            await interaction.response.send_message(
                f"🛠️ **Managing Event #{event_id}** — Choose an action below:",
                embed=embed,
                view=view,
                ephemeral=True,
            )
            return

        events = await self.db.get_events_for_guild(interaction.guild.id)
        if not events:
            await interaction.response.send_message(
                "📅 No active events found on this server. Use `/event_create` to plan one!",
                ephemeral=True,
            )
            return

        view = EventManagerDashboardView(self, events)
        await interaction.response.send_message(
            "⚙️ **Event Management Dashboard**\nSelect an event from the dropdown below to conclude it or remove it from the channel:",
            view=view,
            ephemeral=True,
        )

    @app_commands.command(
        name="event_summary",
        description="View RSVP attendance breakdown for an event",
    )
    @app_commands.describe(event_id="Numeric ID of the event")
    async def event_summary_slash(self, interaction: discord.Interaction, event_id: int) -> None:
        if not self.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Administrators and the Event Management team may view event summaries.", ephemeral=True
            )
            return

        if not interaction.guild:
            await interaction.response.send_message("This can only be used in a server.", ephemeral=True)
            return
        event = await self.db.get_event_for_guild(event_id, interaction.guild.id)
        if not event:
            await interaction.response.send_message(f"Event #{event_id} not found.", ephemeral=True)
            return

        await interaction.response.send_message(
            embed=await self.build_event_summary_embed(event, interaction.guild),
            ephemeral=True,
        )


    @event_group.command(name="open_checkin")
    async def open_checkin_cmd(
        self, ctx: commands.Context, event_id: int,
        code: Optional[str] = None,
    ) -> None:
        """Open attendance check-in (organizer); announces code privately."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only organizers may open check-in.")
            return
        assert ctx.guild is not None
        result = await self.open_checkin(ctx.guild, event_id, code)
        if result["success"]:
            code_text = (
                f" Code word: **{result['code']}** — announce it at the "
                "venue; members use **Code Check-In** or "
                f"`!event checkin {event_id} <code>`."
                if result.get("code") else ""
            )
            await ctx.send(
                f"🎟️ Check-in open for event #{event_id}. Members can tap "
                f"**Check In** on the event card.{code_text}"
            )
        else:
            await ctx.send(f"⚠️ {result['error']}")

    @event_group.command(name="close_checkin")
    async def close_checkin_cmd(
        self, ctx: commands.Context, event_id: int
    ) -> None:
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only organizers may close check-in.")
            return
        assert ctx.guild is not None
        event = await self.db.get_event_for_guild(event_id, ctx.guild.id)
        if not event:
            await ctx.send(f"⚠️ Event #{event_id} not found.")
            return
        await self.db.close_event_checkin(event_id, guild_id=ctx.guild.id)
        attendance = await self.db.get_event_attendance(event_id)
        await ctx.send(
            f"🎟️ Check-in closed for event #{event_id}: "
            f"{len(attendance)} checked in."
        )

    @event_group.command(name="checkin")
    async def checkin_cmd(
        self, ctx: commands.Context, event_id: int, code: str
    ) -> None:
        """Check in with the organizer's code word."""
        assert ctx.guild is not None
        ok, message = await self.attempt_checkin(
            ctx.guild, ctx.author, event_id, method="code", code=code
        )
        await ctx.send(("✅ " if ok else "⚠️ ") + message)

    @event_group.command(name="calendar")
    async def calendar_cmd(
        self, ctx: commands.Context, event_id: int
    ) -> None:
        """Get the .ics file + Google Calendar link for an event."""
        assert ctx.guild is not None
        event = await self.db.get_event_for_guild(event_id, ctx.guild.id)
        if not event:
            await ctx.send(f"⚠️ Event #{event_id} not found.")
            return
        ics, url = self.calendar_payload(event)
        if not ics and not url:
            await ctx.send(
                "⚠️ Calendar export unavailable (no parseable start time)."
            )
            return
        file = (
            discord.File(io.BytesIO(ics.encode("utf-8")),
                         filename=f"clubhub-event-{event_id}.ics")
            if ics else None
        )
        await ctx.send(
            f"🗓️ **{event['title']}**\nGoogle Calendar: {url}", file=file
        )

    @event_group.command(name="feedback")
    async def feedback_cmd(
        self, ctx: commands.Context, event_id: int
    ) -> None:
        """Organizer feedback + attendance summary for an event."""
        if not self.is_user_organizer(ctx.author):
            await ctx.send("⛔ Only organizers may view feedback summaries.")
            return
        assert ctx.guild is not None
        event = await self.db.get_event_for_guild(event_id, ctx.guild.id)
        if not event:
            await ctx.send(f"⚠️ Event #{event_id} not found.")
            return
        await ctx.send(
            embed=await self.build_event_summary_embed(event, ctx.guild)
        )

    @commands.command(name="event_open_checkin")
    async def event_open_checkin_standalone_cmd(
        self, ctx: commands.Context, event_id: int,
        code: Optional[str] = None,
    ) -> None:
        await self.open_checkin_cmd(ctx, event_id=event_id, code=code)

    @commands.command(name="event_checkin")
    async def event_checkin_standalone_cmd(
        self, ctx: commands.Context, event_id: int, code: str
    ) -> None:
        await self.checkin_cmd(ctx, event_id=event_id, code=code)

    @commands.command(name="event_calendar")
    async def event_calendar_standalone_cmd(
        self, ctx: commands.Context, event_id: int
    ) -> None:
        await self.calendar_cmd(ctx, event_id=event_id)

    @app_commands.command(
        name="event_calendar",
        description="Get the .ics file + Google Calendar link for an event",
    )
    @app_commands.describe(event_id="Numeric ID of the event")
    async def event_calendar_slash(
        self, interaction: discord.Interaction, event_id: int
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "This can only be used in a server.", ephemeral=True
            )
            return
        event = await self.db.get_event_for_guild(
            event_id, interaction.guild.id
        )
        if not event:
            await interaction.response.send_message(
                f"Event #{event_id} not found.", ephemeral=True
            )
            return
        ics, url = self.calendar_payload(event)
        if not ics and not url:
            await interaction.response.send_message(
                "Calendar export unavailable for this event.",
                ephemeral=True,
            )
            return
        file = (
            discord.File(io.BytesIO(ics.encode("utf-8")),
                         filename=f"clubhub-event-{event_id}.ics")
            if ics else None
        )
        await interaction.response.send_message(
            f"🗓️ **{event['title']}**\nGoogle Calendar: {url}",
            file=file, ephemeral=True,
        )

    @app_commands.command(
        name="event_checkin",
        description="Check in to an event (code word optional)",
    )
    @app_commands.describe(
        event_id="Numeric ID of the event",
        code="Code word announced by the organizer (optional)",
    )
    async def event_checkin_slash(
        self, interaction: discord.Interaction, event_id: int,
        code: Optional[str] = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "This can only be used in a server.", ephemeral=True
            )
            return
        ok, message = await self.attempt_checkin(
            interaction.guild, interaction.user, event_id,
            method="code" if code else "button", code=code,
        )
        await interaction.response.send_message(
            ("✅ " if ok else "⚠️ ") + message, ephemeral=True
        )

    @app_commands.command(
        name="event_open_checkin",
        description="Open attendance check-in for a published event",
    )
    @app_commands.describe(event_id="Numeric ID of the event")
    async def event_open_checkin_slash(
        self, interaction: discord.Interaction, event_id: int
    ) -> None:
        if not self.is_user_organizer(interaction.user):
            await interaction.response.send_message(
                "⛔ Only organizers may open check-in.", ephemeral=True
            )
            return
        assert interaction.guild is not None
        result = await self.open_checkin(interaction.guild, event_id)
        if result["success"]:
            code_text = (
                f" Code word: **{result['code']}**"
                if result.get("code") else ""
            )
            await interaction.response.send_message(
                f"🎟️ Check-in open for event #{event_id}.{code_text}",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"⚠️ {result['error']}", ephemeral=True
            )


async def setup(bot: ClubHubBot) -> None:
    await bot.add_cog(EventsCog(bot))
