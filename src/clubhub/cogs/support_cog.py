"""Phase 5: ticket transcripts, satisfaction ratings, escalation,
committee dashboard.

Decisions where the spec was silent (documented for Raad):
- Accepted-then-closed tickets get a full transcript; declined requests
  get a short record entry in the same archive (no channel ever existed).
  No satisfaction DM for declined requests.
- Transcript text is always stored in SQLite first. If the archive
  channel is missing/unwritable, closure still succeeds, the failure is
  recorded, and staff can re-export later with ``!transcript <id>``.
- Sensitive transcripts go ONLY to the private (HR) archive channel and
  sensitive rating comments are only shown to HR/Core/Admin. Aggregate
  satisfaction scores are visible to Support/Core.
- Escalation "unanswered" anchor: pending = submission time; open =
  acceptance time until first staff reply, then the requester's latest
  message if it is newer than the last staff reply. Staff reply =
  message in the ticket channel from an authorized handler who is not
  the requester (tracked in tickets.first/last_staff_reply_at).
- Dashboard "inactive" is defined from recorded signals only (no
  interests / RSVP / check-in / task / ticket); the bot does not track
  ordinary chat activity, and the embed footer says so.
"""

from __future__ import annotations

import io
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple, Union
from zoneinfo import ZoneInfo

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from clubhub.bot import ClubHubBot

logger = logging.getLogger("clubhub.support")


# -- pure helpers (unit-tested without Discord) -------------------------------

def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _fmt_local(value: Optional[str], tz: ZoneInfo) -> str:
    dt = _parse_iso(value)
    if dt is None:
        return str(value or "—")
    return dt.astimezone(tz).strftime("%Y-%m-%d %I:%M %p %Z")


def format_message_line(message: Any, tz: ZoneInfo) -> str:
    """One transcript line; tolerant of deleted authors / odd payloads."""
    created = getattr(message, "created_at", None)
    if isinstance(created, datetime):
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        stamp = created.astimezone(tz).strftime("%Y-%m-%d %I:%M %p")
    else:
        stamp = "unknown time"
    author = getattr(message, "author", None)
    name = (getattr(author, "display_name", None)
            or getattr(author, "name", None)
            or (str(author) if author is not None else "deleted user"))
    author_id = getattr(author, "id", "?")
    bot_tag = " [bot]" if getattr(author, "bot", False) else ""
    parts = [f"[{stamp}] {name} ({author_id}){bot_tag}:"]
    content = (getattr(message, "content", "") or "").strip()
    if content:
        parts.append(content)
    for attachment in getattr(message, "attachments", []) or []:
        url = getattr(attachment, "url", None)
        filename = getattr(attachment, "filename", "attachment")
        parts.append(f"[attachment: {filename} {url or ''}]".rstrip())
    for embed in getattr(message, "embeds", []) or []:
        title = getattr(embed, "title", None) or ""
        description = getattr(embed, "description", None) or ""
        summary = " — ".join(p for p in (title, description) if p)
        parts.append(f"[embed: {summary[:300]}]" if summary else "[embed]")
    for sticker in getattr(message, "stickers", []) or []:
        parts.append(f"[sticker: {getattr(sticker, 'name', 'sticker')}]")
    if len(parts) == 1:
        parts.append("[no text content]")
    return " ".join(parts)


def build_transcript_text(ticket: Dict[str, Any], messages: Sequence[Any],
                          tz: ZoneInfo, close_reason: str = "",
                          truncated: bool = False,
                          note: str = "") -> str:
    """Plain-text transcript: metadata header + ordered message history."""
    lines = [
        f"ClubHub ticket transcript — {ticket.get('ticket_id')}",
        "=" * 60,
        f"Category: {ticket.get('category_name')} ({ticket.get('category_key')})",
        f"Subject: {ticket.get('subject')}",
        f"Description: {ticket.get('description')}",
        f"Requester: {ticket.get('requester_name')} ({ticket.get('requester_id')})",
        f"Opened: {_fmt_local(ticket.get('created_at'), tz)}",
    ]
    if ticket.get("accepted_by_name") or ticket.get("accepted_by_id"):
        lines.append(
            f"Accepted by: {ticket.get('accepted_by_name') or '—'} "
            f"({ticket.get('accepted_by_id') or '—'}) at "
            f"{_fmt_local(ticket.get('accepted_at'), tz)}")
    if ticket.get("closed_at"):
        lines.append(f"Closed: {_fmt_local(ticket.get('closed_at'), tz)}")
    if ticket.get("closed_by_id"):
        lines.append(f"Closed by ID: {ticket['closed_by_id']}")
    reason = close_reason or ticket.get("outcome_reason") or ""
    if reason:
        lines.append(f"Close/decline reason: {reason}")
    lines.append(f"Status: {ticket.get('status')}")
    if note:
        lines.append(f"Note: {note}")
    lines += ["", "-" * 60, ""]
    if messages:
        lines.extend(format_message_line(m, tz) for m in messages)
    else:
        lines.append("(no messages recorded)")
    if truncated:
        lines.append("")
        lines.append("[transcript truncated at the configured message cap; "
                     "earliest messages shown]")
    return "\n".join(lines) + "\n"


def escalation_due(ticket: Dict[str, Any], now: datetime,
                   threshold_hours: float, repeat_hours: float
                   ) -> Optional[Tuple[str, str, int, float]]:
    """Return (kind, anchor_iso, level, wait_hours) if this ticket is due
    an escalation ping now, else None. Level 1 at the threshold, then
    +1 per repeat interval. The anchor identifies the wait cycle, so a
    staff reply (new anchor later) starts a fresh cycle."""
    status = ticket.get("status")
    if status == "pending_review":
        kind = "pending_review"
        anchor = _parse_iso(ticket.get("created_at"))
    elif status == "open":
        kind = "awaiting_staff"
        accepted = _parse_iso(ticket.get("accepted_at")) \
            or _parse_iso(ticket.get("created_at"))
        last_staff = _parse_iso(ticket.get("last_staff_reply_at"))
        last_requester = _parse_iso(ticket.get("last_requester_message_at"))
        if last_staff is None:
            anchor = accepted
        elif last_requester is not None and last_requester > last_staff:
            anchor = last_requester
        else:
            return None  # staff replied last: answered
    else:
        return None
    if anchor is None:
        return None
    wait_hours = (now - anchor).total_seconds() / 3600.0
    if wait_hours < threshold_hours:
        return None
    level = 1 + int((wait_hours - threshold_hours) // repeat_hours)
    return kind, anchor.isoformat(), level, wait_hours


def satisfaction_summary_text(ratings: Sequence[Dict[str, Any]],
                              include_sensitive_comments: bool,
                              recent: int = 5) -> str:
    if not ratings:
        return "No satisfaction ratings yet."
    values = [int(r["rating"]) for r in ratings if r.get("rating")]
    avg = sum(values) / len(values)
    dist = {n: values.count(n) for n in range(1, 6)}
    lines = [
        f"**Average:** {avg:.2f}⭐ from {len(values)} rating(s)",
        "**Distribution:** " + " · ".join(
            f"{n}⭐×{dist[n]}" for n in range(5, 0, -1)),
    ]
    comments = [r for r in ratings if (r.get("comment") or "").strip()]
    visible = [r for r in comments
               if include_sensitive_comments or not r.get("sensitive")]
    hidden = len(comments) - len(visible)
    if visible:
        lines.append("**Recent comments:**")
        for r in visible[:recent]:
            tag = " 🔒" if r.get("sensitive") else ""
            lines.append(f"• {r['rating']}⭐ {r['ticket_id']}{tag}: "
                         f"{str(r['comment'])[:200]}")
    if hidden:
        lines.append(f"({hidden} sensitive comment(s) hidden — HR/Core only)")
    return "\n".join(lines)


def _fmt_hours(hours: Optional[float]) -> str:
    if hours is None:
        return "—"
    if hours < 1:
        return f"{int(round(hours * 60))}m"
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{hours / 24:.1f}d"


def build_dashboard_embed(data: Dict[str, Any], include_budget: bool,
                          color: int, inactive_days: int) -> discord.Embed:
    embed = discord.Embed(title="📊 Committee Dashboard", color=color,
                          timestamp=datetime.now(timezone.utc))
    embed.add_field(
        name="👥 Members",
        value=(f"Known profiles: **{data.get('members_total', 0)}**\n"
               f"Joined last 30d: **{data.get('joined_30d', 0)}**"),
        inline=True)
    interests = sorted((data.get("interest_counts") or {}).items(),
                       key=lambda kv: (-kv[1], kv[0]))[:5]
    embed.add_field(
        name="🎯 Top interests",
        value=("\n".join(f"{name}: **{count}**" for name, count in interests)
               or "No interests picked yet."),
        inline=True)
    embed.add_field(
        name="🎫 Tickets",
        value=(f"Open: **{data.get('tickets_open', 0)}** · "
               f"Pending review: **{data.get('tickets_pending', 0)}**\n"
               f"Closed 30d: **{data.get('tickets_closed_30d', 0)}** · "
               f"Declined 30d: **{data.get('tickets_declined_30d', 0)}**\n"
               f"Avg first staff reply: "
               f"**{_fmt_hours(data.get('avg_first_response_hours'))}** · "
               f"Avg close: **{_fmt_hours(data.get('avg_close_hours'))}**\n"
               f"Satisfaction: "
               + (f"**{data['satisfaction_avg']:.2f}⭐** "
                  f"({data.get('satisfaction_count', 0)})"
                  if data.get("satisfaction_avg") is not None else "—")),
        inline=False)
    event_lines = []
    next_event = data.get("next_event")
    if next_event:
        event_lines.append(f"Next: **{next_event.get('title')}** "
                           f"({next_event.get('going', 0)} going)")
    for event in data.get("recent_events") or []:
        line = (f"• {event.get('title')}: {event.get('going', 0)} going, "
                f"{event.get('attended', 0)} checked in")
        if event.get("feedback_avg") is not None:
            line += (f", feedback {event['feedback_avg']:.1f}⭐ "
                     f"({event.get('feedback_count', 0)})")
        event_lines.append(line)
    embed.add_field(name="📅 Events (attendance trend)",
                    value="\n".join(event_lines) or "No events yet.",
                    inline=False)
    embed.add_field(
        name="🗂️ Tasks",
        value=(f"Open: **{data.get('tasks_open', 0)}** · "
               f"Overdue: **{data.get('tasks_overdue', 0)}**"),
        inline=True)
    if include_budget:
        paisa = int(data.get("budget_balance_paisa") or 0)
        sign = "-" if paisa < 0 else ""
        embed.add_field(
            name="💰 Budget balance",
            value=f"**{sign}৳{abs(paisa) / 100:,.2f}**",
            inline=True)
    inactive = data.get("inactive_members") or []
    embed.add_field(
        name=f"💤 Possibly inactive ({len(inactive)} shown)",
        value=("\n".join(
            f"• {m.get('user_name') or m.get('user_id')} "
            f"(<@{m.get('user_id')}>)"
            for m in inactive) or "None flagged."),
        inline=False)
    embed.set_footer(text=(
        f"'Inactive' = joined {inactive_days}+ days ago with no interests, "
        "RSVP/check-in, task or ticket on record. Ordinary chat activity "
        "is not tracked."))
    return embed


# -- views / modals -------------------------------------------------------------

_TICKET_ID_RE = re.compile(r"ticket-\d+", re.IGNORECASE)


def _ticket_id_from_interaction(interaction: discord.Interaction) -> Optional[str]:
    message = getattr(interaction, "message", None)
    for embed in getattr(message, "embeds", []) or []:
        for text in (getattr(embed, "title", "") or "",
                     getattr(getattr(embed, "footer", None), "text", "") or "",
                     getattr(embed, "description", "") or ""):
            match = _TICKET_ID_RE.search(text)
            if match:
                return match.group(0).lower()
    match = _TICKET_ID_RE.search(getattr(message, "content", "") or "")
    return match.group(0).lower() if match else None


class SatisfactionCommentModal(ui.Modal, title="Ticket feedback"):
    comment = ui.TextInput(label="Anything we should improve?",
                           style=discord.TextStyle.paragraph,
                           required=False, max_length=1000)

    def __init__(self, cog: "SupportCog", ticket_id: str):
        super().__init__()
        self.cog = cog
        self.ticket_id = ticket_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, message = await self.cog.submit_rating(
            interaction.user.id, self.ticket_id,
            comment=str(self.comment.value).strip() or None)
        await interaction.response.send_message(
            ("✅ " if ok else "⚠️ ") + message, ephemeral=True)


class SatisfactionView(ui.View):
    """Persistent 1-5 star buttons DM'd to the requester on closure.
    Static custom_ids; the ticket id is parsed from the DM embed."""

    def __init__(self, cog: Optional["SupportCog"] = None):
        super().__init__(timeout=None)
        self.cog = cog

    async def _rate(self, interaction: discord.Interaction, rating: int) -> None:
        if not self.cog:
            return
        ticket_id = _ticket_id_from_interaction(interaction)
        if not ticket_id:
            await interaction.response.send_message(
                "Ticket could not be determined.", ephemeral=True)
            return
        ok, message = await self.cog.submit_rating(
            interaction.user.id, ticket_id, rating=rating)
        await interaction.response.send_message(
            ("✅ " if ok else "⚠️ ")
            + (f"You rated it {rating}⭐. " if ok else "") + message,
            ephemeral=True)

    @ui.button(label="1⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:satisfaction_1")
    async def rate_1(self, interaction: discord.Interaction, button: ui.Button):
        await self._rate(interaction, 1)

    @ui.button(label="2⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:satisfaction_2")
    async def rate_2(self, interaction: discord.Interaction, button: ui.Button):
        await self._rate(interaction, 2)

    @ui.button(label="3⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:satisfaction_3")
    async def rate_3(self, interaction: discord.Interaction, button: ui.Button):
        await self._rate(interaction, 3)

    @ui.button(label="4⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:satisfaction_4")
    async def rate_4(self, interaction: discord.Interaction, button: ui.Button):
        await self._rate(interaction, 4)

    @ui.button(label="5⭐", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:satisfaction_5")
    async def rate_5(self, interaction: discord.Interaction, button: ui.Button):
        await self._rate(interaction, 5)

    @ui.button(label="Add comment", style=discord.ButtonStyle.primary,
               emoji="💬", custom_id="clubhub:satisfaction_comment", row=1)
    async def add_comment(self, interaction: discord.Interaction,
                          button: ui.Button):
        if not self.cog:
            return
        ticket_id = _ticket_id_from_interaction(interaction)
        if not ticket_id:
            await interaction.response.send_message(
                "Ticket could not be determined.", ephemeral=True)
            return
        await interaction.response.send_modal(
            SatisfactionCommentModal(self.cog, ticket_id))


# -- cog ------------------------------------------------------------------------

class SupportCog(commands.Cog, name="Support"):
    """Transcripts, satisfaction, escalation, dashboard."""

    def __init__(self, bot: "ClubHubBot"):
        self.bot = bot
        self.config = bot.config
        self.db = bot.db
        self.cfg = bot.config.support
        self.tz = ZoneInfo(self.cfg.timezone)
        if self.cfg.enabled and (self.cfg.escalation_enabled
                                 or self.cfg.transcript_retention_days > 0):
            self.support_worker.change_interval(
                minutes=max(1, self.cfg.escalation_check_minutes))
            self.support_worker.start()

    def cog_unload(self) -> None:
        self.support_worker.cancel()

    # -- helpers -----------------------------------------------------------

    def _resolve_channel(self, guild, ref) -> Optional[Any]:
        if guild is None or ref is None:
            return None
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            channel = guild.get_channel(int(ref))
            if channel is not None:
                return channel
        name = str(ref).lower().lstrip("#")
        return discord.utils.find(
            lambda c: c.name.lower() == name,
            getattr(guild, "text_channels", []) or [])

    @staticmethod
    def _norm(value: Union[str, int]) -> str:
        return str(value).strip().lower()

    def _has_role(self, member: Any, refs: Sequence[Union[str, int]]) -> bool:
        wanted = {self._norm(r) for r in refs}
        return any(
            self._norm(getattr(r, "name", "")) in wanted
            or str(getattr(r, "id", "")) in wanted
            for r in getattr(member, "roles", []) or [])

    def is_admin(self, member: Any) -> bool:
        perms = getattr(member, "guild_permissions", None)
        if perms is not None and getattr(perms, "administrator", False):
            return True
        return self._has_role(member, self.config.roles.admin_roles)

    def is_core(self, member: Any) -> bool:
        return self.is_admin(member) or self._has_role(member, self.cfg.core_roles)

    def is_committee(self, member: Any) -> bool:
        return self.is_core(member) or self._has_role(
            member, [self.cfg.committee_role])

    def is_support(self, member: Any) -> bool:
        return self.is_core(member) or self._has_role(
            member, self.config.roles.support_roles)

    def is_hr(self, member: Any) -> bool:
        return self.is_core(member) or self._has_role(
            member, self.config.roles.private_concern_roles)

    def _is_sensitive(self, ticket: Dict[str, Any]) -> bool:
        cat_cfg = self.config.tickets.categories.get(
            ticket.get("category_key") or "")
        return bool(cat_cfg and cat_cfg.is_sensitive)

    def _archive_ref(self, sensitive: bool):
        return (self.cfg.private_archive_channel if sensitive
                else self.cfg.archive_channel)

    # -- transcripts ---------------------------------------------------------

    async def capture_transcript(self, guild, ticket: Dict[str, Any],
                                 close_reason: str = "") -> bool:
        """Fetch ticket-channel history and store the transcript in DB.
        Called BEFORE channels are deleted. Never raises."""
        if not (self.cfg.enabled and self.cfg.transcripts_enabled):
            return False
        try:
            messages: List[Any] = []
            truncated = False
            channel = None
            if guild is not None and ticket.get("discord_text_channel_id"):
                channel = guild.get_channel(ticket["discord_text_channel_id"])
            note = ""
            if channel is not None and hasattr(channel, "history"):
                cap = self.cfg.transcript_max_messages
                async for message in channel.history(
                        limit=cap + 1, oldest_first=True):
                    if len(messages) >= cap:
                        truncated = True
                        break
                    messages.append(message)
            else:
                note = "ticket channel unavailable at capture time"
            text = build_transcript_text(
                ticket, messages, self.tz, close_reason=close_reason,
                truncated=truncated, note=note)
            await self.db.upsert_transcript(
                ticket["ticket_id"], ticket["guild_id"],
                self._is_sensitive(ticket), "closed", text, len(messages),
                status="captured" if not note else "failed",
                error=note or None)
            return True
        except Exception as e:  # closure must never block on transcripts
            logger.warning("Transcript capture failed for %s: %s",
                           ticket.get("ticket_id"), e)
            try:
                await self.db.upsert_transcript(
                    ticket["ticket_id"], ticket["guild_id"],
                    self._is_sensitive(ticket), "closed",
                    build_transcript_text(
                        ticket, [], self.tz, close_reason=close_reason,
                        note=f"capture failed: {e}"),
                    0, status="failed", error=str(e))
            except Exception:
                pass
            return False

    async def post_transcript(self, guild, ticket: Dict[str, Any]) -> bool:
        """Post the stored transcript file to the right archive channel.
        Sensitive -> private archive only. Missing channel = recorded
        failure, text kept in DB for !transcript re-export."""
        if not (self.cfg.enabled and self.cfg.transcripts_enabled):
            return False
        row = await self.db.get_transcript(ticket["ticket_id"])
        if row is None:
            return False
        if row["status"] == "posted":
            return True
        sensitive = bool(row["sensitive"])
        channel = self._resolve_channel(guild, self._archive_ref(sensitive))
        if channel is None:
            await self.db.mark_transcript_failed(
                ticket["ticket_id"],
                f"archive channel {self._archive_ref(sensitive)!r} not found")
            logger.warning(
                "Transcript for %s kept in DB: archive channel %r missing",
                ticket["ticket_id"], self._archive_ref(sensitive))
            return False
        embed = discord.Embed(
            title=f"{'🔒 ' if sensitive else ''}Transcript {ticket['ticket_id']}",
            description=(
                f"**Category:** {ticket.get('category_name')}\n"
                f"**Requester:** <@{ticket.get('requester_id')}>\n"
                f"**Subject:** {ticket.get('subject')}\n"
                f"**Messages:** {row['message_count']}"),
            color=self.config.community.branding.color,
            timestamp=datetime.now(timezone.utc))
        file = discord.File(
            io.BytesIO((row["text"] or "").encode("utf-8")),
            filename=f"{ticket['ticket_id']}-transcript.txt")
        try:
            message = await channel.send(embed=embed, file=file)
        except Exception as e:
            await self.db.mark_transcript_failed(ticket["ticket_id"], str(e))
            logger.warning("Transcript post failed for %s: %s",
                           ticket["ticket_id"], e)
            return False
        await self.db.mark_transcript_posted(
            ticket["ticket_id"], channel.id, message.id)
        return True

    async def record_declined(self, guild, ticket: Dict[str, Any],
                              reason: str) -> None:
        """Short archive record for a declined request (no rating DM)."""
        if not (self.cfg.enabled and self.cfg.transcripts_enabled):
            return
        try:
            text = build_transcript_text(
                ticket, [], self.tz, close_reason=reason,
                note="request declined at review; no ticket channel existed")
            await self.db.upsert_transcript(
                ticket["ticket_id"], ticket["guild_id"],
                self._is_sensitive(ticket), "declined", text, 0)
            await self.post_transcript(guild, ticket)
        except Exception as e:
            logger.warning("Declined-record failed for %s: %s",
                           ticket.get("ticket_id"), e)

    async def on_ticket_closed(self, guild, ticket: Dict[str, Any]) -> None:
        """Post-closure hook: archive transcript + satisfaction DM.
        Never raises into the closure flow."""
        try:
            await self.post_transcript(guild, ticket)
        except Exception as e:
            logger.warning("post_transcript hook failed: %s", e)
        try:
            await self.prompt_satisfaction(guild, ticket)
        except Exception as e:
            logger.warning("satisfaction prompt failed: %s", e)

    async def export_transcript(self, member, guild, ticket_id: str
                                ) -> Tuple[bool, str, Optional[discord.File]]:
        ticket_id = ticket_id.strip().lower()
        ticket = await self.db.get_ticket(ticket_id)
        row = await self.db.get_transcript(ticket_id)
        if ticket is None or row is None or ticket["guild_id"] != guild.id:
            return False, f"No transcript stored for `{ticket_id}`.", None
        if row["status"] == "purged" or not row["text"]:
            return False, (f"Transcript for `{ticket_id}` was purged by "
                           "the retention policy."), None
        if row["sensitive"]:
            if not self.is_hr(member):
                return False, ("⛔ Sensitive transcripts are HR/Core only."), None
        elif not self.is_support(member):
            return False, "⛔ Only Support/Core can export transcripts.", None
        file = discord.File(io.BytesIO(row["text"].encode("utf-8")),
                            filename=f"{ticket_id}-transcript.txt")
        return True, f"Transcript for `{ticket_id}` ({row['status']}):", file

    # -- satisfaction --------------------------------------------------------

    async def prompt_satisfaction(self, guild, ticket: Dict[str, Any]) -> bool:
        if not (self.cfg.enabled and self.cfg.satisfaction_enabled):
            return False
        claimed = await self.db.claim_rating_prompt(
            ticket["ticket_id"], ticket["guild_id"], ticket["requester_id"],
            self._is_sensitive(ticket))
        if not claimed:
            return False
        requester = guild.get_member(ticket["requester_id"]) if guild else None
        if requester is None:
            logger.info("Satisfaction DM skipped for %s: requester gone",
                        ticket["ticket_id"])
            return False
        embed = discord.Embed(
            title=f"How was your support? ({ticket['ticket_id']})",
            description=("Your ticket is closed. Tap a star rating — you can "
                         f"change it within {self.cfg.satisfaction_window_days} "
                         "days. A comment is optional."),
            color=self.config.community.branding.color)
        embed.set_footer(text=f"ticket {ticket['ticket_id']}")
        try:
            await requester.send(embed=embed, view=SatisfactionView(self))
        except Exception as e:  # closed DMs: log and skip, no fallback
            logger.info("Satisfaction DM failed for %s: %s",
                        ticket["ticket_id"], e)
            return False
        return True

    async def submit_rating(self, user_id: int, ticket_id: str,
                            rating: Optional[int] = None,
                            comment: Optional[str] = None,
                            now: Optional[datetime] = None
                            ) -> Tuple[bool, str]:
        row = await self.db.get_rating(ticket_id)
        if row is None:
            return False, "No rating prompt exists for that ticket."
        if int(row["requester_id"]) != int(user_id):
            return False, "Only the ticket requester can rate it."
        if rating is not None and not (1 <= int(rating) <= 5):
            return False, "Rating must be 1-5 stars."
        prompted = _parse_iso(row["prompted_at"])
        now = now or datetime.now(timezone.utc)
        if prompted is not None and now > prompted + timedelta(
                days=self.cfg.satisfaction_window_days):
            return False, (f"The {self.cfg.satisfaction_window_days}-day "
                           "rating window has closed.")
        await self.db.upsert_rating(ticket_id, rating=rating, comment=comment)
        return True, "Thanks for the feedback!"

    async def satisfaction_text(self, member, guild) -> Tuple[bool, str]:
        if not (self.is_support(member) or self.is_hr(member)):
            return False, "⛔ Only Support/HR/Core can view satisfaction scores."
        ratings = await self.db.list_ratings(guild.id)
        return True, satisfaction_summary_text(
            ratings, include_sensitive_comments=self.is_hr(member))

    # -- escalation ----------------------------------------------------------

    async def run_escalations(self, now: Optional[datetime] = None) -> int:
        """Ping handling roles for unanswered tickets. DB-claimed per
        wait-cycle/level, so restarts and repeat passes never re-spam."""
        if not (self.cfg.enabled and self.cfg.escalation_enabled):
            return 0
        now = now or datetime.now(timezone.utc)
        sent = 0
        for ticket in await self.db.get_escalation_candidates():
            due = escalation_due(ticket, now,
                                 self.cfg.escalation_threshold_hours,
                                 self.cfg.escalation_repeat_hours)
            if due is None:
                continue
            kind, anchor, level, wait_hours = due
            guild = self.bot.get_guild(ticket["guild_id"])
            if guild is None:
                continue
            claimed = await self.db.claim_escalation(
                ticket["ticket_id"], kind, anchor, level)
            if not claimed:
                continue
            sensitive = self._is_sensitive(ticket)
            cat_cfg = self.config.tickets.categories.get(
                ticket.get("category_key") or "")
            channel = None
            if ticket.get("review_channel_id"):
                channel = guild.get_channel(ticket["review_channel_id"])
            if channel is None and cat_cfg is not None:
                channel = self._resolve_channel(guild, cat_cfg.review_channel)
            if channel is None:
                logger.warning(
                    "Escalation for %s: review channel missing",
                    ticket["ticket_id"])
                continue
            ping = ""
            if self.cfg.escalation_ping_role:
                role_refs = (self.config.roles.private_concern_roles
                             if sensitive
                             else self.config.roles.support_roles)
                roles = []
                for ref in role_refs:
                    role = None
                    if isinstance(ref, int) or str(ref).isdigit():
                        role = guild.get_role(int(ref))
                    if role is None:
                        role = discord.utils.find(
                            lambda r: r.name.lower() == str(ref).lower(),
                            guild.roles)
                    if role is not None:
                        roles.append(role)
                ping = " ".join(r.mention for r in roles)
            what = ("waiting for review" if kind == "pending_review"
                    else "waiting for a staff reply")
            try:
                await channel.send(
                    f"{ping} ⏰ **Escalation (level {level}):** ticket "
                    f"`{ticket['ticket_id']}` ({ticket.get('category_name')}) "
                    f"from <@{ticket['requester_id']}> has been {what} for "
                    f"**{wait_hours:.1f}h**. Subject: {ticket.get('subject')}")
                sent += 1
            except Exception as e:
                logger.warning("Escalation send failed for %s: %s",
                               ticket["ticket_id"], e)
        return sent

    async def run_retention(self, now: Optional[datetime] = None) -> int:
        days = self.cfg.transcript_retention_days
        if not (self.cfg.enabled and days > 0):
            return 0
        now = now or datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=days)).isoformat()
        purged = 0
        for row in await self.db.list_transcripts_older_than(cutoff):
            guild = self.bot.get_guild(row["guild_id"])
            channel = (guild.get_channel(row["archive_channel_id"])
                       if guild and row["archive_channel_id"] else None)
            if channel is not None and row["archive_message_id"]:
                try:
                    message = await channel.fetch_message(
                        row["archive_message_id"])
                    await message.delete()
                except Exception as e:
                    logger.warning("Retention delete failed for %s: %s",
                                   row["ticket_id"], e)
                    continue
            await self.db.purge_transcript(row["ticket_id"])
            purged += 1
        return purged

    @tasks.loop(minutes=15)
    async def support_worker(self) -> None:
        try:
            await self.run_escalations()
            await self.run_retention()
        except Exception as e:
            logger.warning("Support worker pass failed: %s", e)

    @support_worker.before_loop
    async def before_support_worker(self) -> None:
        await self.bot.wait_until_ready()

    # -- dashboard -------------------------------------------------------------

    async def dashboard_embed(self, member, guild
                              ) -> Tuple[bool, Optional[discord.Embed], str]:
        if not (self.cfg.enabled and self.cfg.dashboard_enabled):
            return False, None, "Dashboard is disabled in config."
        if not self.is_committee(member):
            return False, None, "⛔ Only Committee/Core can view the dashboard."
        data = await self.db.get_dashboard_data(
            guild.id, inactive_days=self.cfg.dashboard_inactive_days,
            inactive_limit=self.cfg.dashboard_inactive_limit)
        # Budget section is Core/Admin only, hidden from plain Committee.
        embed = build_dashboard_embed(
            data, include_budget=self.is_core(member),
            color=self.config.community.branding.color,
            inactive_days=self.cfg.dashboard_inactive_days)
        return True, embed, ""

    # -- commands --------------------------------------------------------------

    @commands.command(name="dashboard")
    async def dashboard_cmd(self, ctx: commands.Context) -> None:
        """Committee dashboard (Committee/Core)."""
        if ctx.guild is None:
            await ctx.send("Use this in the server.")
            return
        ok, embed, message = await self.dashboard_embed(ctx.author, ctx.guild)
        if ok and embed is not None:
            await ctx.send(embed=embed)
        else:
            await ctx.send(message)

    @app_commands.command(name="dashboard",
                          description="Committee dashboard (Committee/Core)")
    async def dashboard_slash(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this in the server.", ephemeral=True)
            return
        ok, embed, message = await self.dashboard_embed(
            interaction.user, interaction.guild)
        if ok and embed is not None:
            await interaction.response.send_message(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    @commands.command(name="satisfaction")
    async def satisfaction_cmd(self, ctx: commands.Context) -> None:
        """Satisfaction summary (Support/Core)."""
        if ctx.guild is None:
            await ctx.send("Use this in the server.")
            return
        ok, text = await self.satisfaction_text(ctx.author, ctx.guild)
        await ctx.send(text[:1900])

    @app_commands.command(name="satisfaction",
                          description="Satisfaction summary (Support/Core)")
    async def satisfaction_slash(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this in the server.", ephemeral=True)
            return
        ok, text = await self.satisfaction_text(
            interaction.user, interaction.guild)
        await interaction.response.send_message(text[:1900], ephemeral=True)

    @commands.command(name="transcript")
    async def transcript_cmd(self, ctx: commands.Context,
                             ticket_id: str = "") -> None:
        """Re-export a stored transcript (Support/Core; sensitive HR/Core).
        Use in a private channel — the file is posted where you run it."""
        if ctx.guild is None or not ticket_id:
            await ctx.send("Usage: `!transcript ticket-0001` (private channel!)")
            return
        ok, text, file = await self.export_transcript(
            ctx.author, ctx.guild, ticket_id)
        if ok and file is not None:
            await ctx.send(text, file=file)
        else:
            await ctx.send(text)

    @app_commands.command(name="transcript",
                          description="Re-export a ticket transcript (staff)")
    @app_commands.describe(ticket_id="e.g. ticket-0001")
    async def transcript_slash(self, interaction: discord.Interaction,
                               ticket_id: str) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Use this in the server.", ephemeral=True)
            return
        ok, text, file = await self.export_transcript(
            interaction.user, interaction.guild, ticket_id)
        if ok and file is not None:
            await interaction.response.send_message(
                text, file=file, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)


async def setup(bot: "ClubHubBot") -> None:
    await bot.add_cog(SupportCog(bot))
