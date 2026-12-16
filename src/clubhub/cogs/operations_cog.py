"""Operations Cog (Phase 4): club operations.

Meeting mode, task board, polls & elections, announcement approval,
budget log (BDT), equipment/room booking, resource library.

Design notes:
- Every row is guild-scoped; every role gate is checked server-side in
  code (never trusted from the client/view).
- Buttons/selects are persistent views; the target row is found by the
  message the component sits on, so they survive restarts.
- Scheduled sends (overdue nudges, booking reminders, poll auto-close)
  are DB-claimed before sending, so restarts never double-send.
- Election / anonymous-poll anonymity: ballots store NO user_id. The
  ballot key is HMAC-SHA256(key=hash(bot token), guild:poll:user), so a
  database dump alone cannot link a voter to a choice, and no display
  ever shows who voted for what. Participation (turnout) is a separate
  table. Honest limit: whoever holds BOTH the bot token and the DB
  could recompute keys and link ballots — true anonymity against the
  bot operator would need aggregate-only storage, which cannot support
  vote changing. Vote change is therefore the trade-off knob.
- Money is integer paisa end-to-end (Decimal only at parse/format).
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from clubhub.bot import ClubHubBot

logger = logging.getLogger("clubhub.operations")


# -- pure helpers (unit-tested directly) ------------------------------------

def _norm(value: Union[str, int]) -> str:
    return str(value).strip().lower()


def parse_amount_paisa(text: str) -> Optional[int]:
    """'1,250.50' / '৳500' / '500tk' -> integer paisa. None if invalid
    or not positive. Decimal, never float."""
    cleaned = (
        str(text).strip().replace(",", "").replace("৳", "")
        .replace("BDT", "").replace("bdt", "").replace("tk", "")
        .replace("Tk", "").strip()
    )
    try:
        amount = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    if amount <= 0:
        return None
    paisa = (amount * 100).to_integral_value()
    if paisa != amount * 100:  # more than 2 decimal places
        return None
    return int(paisa)


def format_bdt(paisa: int) -> str:
    sign = "-" if paisa < 0 else ""
    taka, poisha = divmod(abs(int(paisa)), 100)
    if poisha:
        return f"{sign}৳{taka:,}.{poisha:02d}"
    return f"{sign}৳{taka:,}"


def budget_totals(entries: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Income/expense/balance + per-category nets, voided excluded."""
    income = expense = 0
    by_category: Dict[str, int] = {}
    for e in entries:
        if e.get("voided_by_id") is not None:
            continue
        amount = int(e["amount_paisa"])
        if e["kind"] == "income":
            income += amount
            by_category[e["category"]] = by_category.get(e["category"], 0) + amount
        else:
            expense += amount
            by_category[e["category"]] = by_category.get(e["category"], 0) - amount
    return {
        "income_paisa": income,
        "expense_paisa": expense,
        "balance_paisa": income - expense,
        "by_category": by_category,
    }


def budget_csv(entries: Sequence[Dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["id", "date", "kind", "category", "amount_bdt",
                     "note", "added_by", "voided", "void_reason"])
    for e in entries:
        writer.writerow([
            e["id"], e["entry_date"], e["kind"], e["category"],
            f"{int(e['amount_paisa']) / 100:.2f}", e.get("note", ""),
            e.get("created_by_name", ""),
            "yes" if e.get("voided_by_id") is not None else "no",
            e.get("void_reason") or "",
        ])
    return out.getvalue()


def parse_local_datetime(text: str, tz: ZoneInfo) -> Optional[datetime]:
    """'2026-12-20', '2026-12-20 18:00', '2026-12-20T18:30' in local tz.
    Date-only means end of day (a deadline) — callers needing a start
    time should pass a time. Returns aware UTC datetime."""
    raw = str(text).strip().replace("T", " ")
    for fmt, date_only in (("%Y-%m-%d %H:%M", False), ("%Y-%m-%d", True)):
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue
        if date_only:
            parsed = datetime.combine(parsed.date(), time(23, 59))
        return parsed.replace(tzinfo=tz).astimezone(timezone.utc)
    return None


def valid_resource_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url).strip())
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def voter_key(token: str, guild_id: int, poll_id: int, user_id: int) -> str:
    """Ballot key unlinkable from a DB dump alone (needs the bot token)."""
    key = hashlib.sha256(str(token).encode()).digest()
    msg = f"{guild_id}:{poll_id}:{user_id}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def format_poll_results(poll: Dict[str, Any], counts: Sequence[int],
                        turnout: int) -> str:
    options = json.loads(poll["options_json"])
    total_votes = sum(counts)
    lines = [f"**{poll['question']}**"]
    ranked = sorted(range(len(options)), key=lambda i: -counts[i])
    for i in ranked:
        pct = f" ({counts[i] * 100 // total_votes}%)" if total_votes else ""
        lines.append(f"• {options[i]}: **{counts[i]}**{pct}")
    lines.append(f"Turnout: **{turnout}** voter(s)")
    return "\n".join(lines)


def split_options(text: str) -> List[str]:
    """'A | B | C' or comma/newline separated -> clean option list."""
    parts = re.split(r"[|\n]", text) if "|" in text or "\n" in text \
        else text.split(",")
    seen: List[str] = []
    for part in parts:
        cleaned = part.strip()
        if cleaned and cleaned.lower() not in {s.lower() for s in seen}:
            seen.append(cleaned[:100])
    return seen[:25]


def parse_poll_text(text: str):
    """Accept both documented forms:
    'Question? ; A | B ; 2026-12-25 18:00' and 'Question? | A | B'.
    Returns (question, options, closes_text) or None if unusable."""
    raw = str(text or "").strip()
    if not raw:
        return None
    if ";" in raw:
        parts = [part.strip() for part in raw.split(";")]
        if len(parts) < 2 or not parts[0]:
            return None
        options = split_options(parts[1])
        if len(options) < 2:
            return None
        return parts[0], options, parts[2] if len(parts) > 2 else ""
    if "|" in raw:
        parts = [part.strip() for part in raw.split("|") if part.strip()]
        if len(parts) < 3:
            return None
        options = split_options(" | ".join(parts[1:]))
        if len(options) < 2:
            return None
        return parts[0], options, ""
    return None


def parse_budget_text(text: str, categories: Sequence[str]):
    """Accept '1 Other TEST entry', '1 ; Other ; TEST entry' and
    multi-word categories ('500 Student Development snacks').
    Returns (amount, category, note) or None."""
    raw = str(text or "").strip()
    if not raw:
        return None
    if ";" in raw:
        parts = [part.strip() for part in raw.split(";")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            return None
        return parts[0], parts[1], "; ".join(parts[2:]).strip()
    tokens = raw.split()
    if len(tokens) < 2:
        return None
    amount, rest = tokens[0], tokens[1:]
    # Longest configured category that prefixes the rest wins.
    for category in sorted(categories, key=len, reverse=True):
        words = category.split()
        if [w.lower() for w in rest[:len(words)]] == [w.lower() for w in words]:
            return amount, category, " ".join(rest[len(words):]).strip()
    return amount, rest[0], " ".join(rest[1:]).strip()


# -- modals -------------------------------------------------------------------

class MeetingEndModal(ui.Modal, title="End meeting — minutes"):
    notes = ui.TextInput(label="Notes", style=discord.TextStyle.paragraph,
                         required=False, max_length=1500)
    decisions = ui.TextInput(label="Decisions (one per line)",
                             style=discord.TextStyle.paragraph,
                             required=False, max_length=1500)
    actions = ui.TextInput(
        label="Action items: task | @owner-id | YYYY-MM-DD",
        style=discord.TextStyle.paragraph, required=False, max_length=1500,
        placeholder="Book the hall | 123456789 | 2026-12-25")

    def __init__(self, cog: "OperationsCog", meeting_id: int):
        super().__init__()
        self.cog = cog
        self.meeting_id = meeting_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, msg = await self.cog.finish_meeting(
            interaction.guild, interaction.user, self.meeting_id,
            notes=str(self.notes.value), decisions=str(self.decisions.value),
            action_lines=str(self.actions.value))
        await interaction.response.send_message(msg, ephemeral=True)


class AnnouncementModal(ui.Modal, title="Draft announcement"):
    ann_title = ui.TextInput(label="Title", max_length=200)
    body = ui.TextInput(label="Announcement text",
                        style=discord.TextStyle.paragraph, max_length=1800)
    target = ui.TextInput(label="Target channel (blank = announcements)",
                          required=False, max_length=100)
    mention = ui.TextInput(label="Ping @everyone? (yes/no — approver confirms)",
                           required=False, max_length=3)

    def __init__(self, cog: "OperationsCog", announcement_id: Optional[int] = None):
        super().__init__()
        self.cog = cog
        self.announcement_id = announcement_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if self.announcement_id is not None:
            ok, msg = await self.cog.edit_announcement(
                interaction.guild, interaction.user, self.announcement_id,
                str(self.ann_title.value), str(self.body.value))
        else:
            ok, msg = await self.cog.draft_announcement(
                interaction.guild, interaction.user,
                str(self.ann_title.value), str(self.body.value),
                target=str(self.target.value).strip() or None,
                mention_everyone=str(self.mention.value).strip().lower()
                in ("yes", "y"))
        await interaction.response.send_message(msg, ephemeral=True)


class RejectModal(ui.Modal, title="Reject announcement"):
    reason = ui.TextInput(label="Reason (sent to the drafter)",
                          style=discord.TextStyle.paragraph, max_length=500)

    def __init__(self, cog: "OperationsCog", announcement_id: int):
        super().__init__()
        self.cog = cog
        self.announcement_id = announcement_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, msg = await self.cog.reject_announcement(
            interaction.guild, interaction.user, self.announcement_id,
            str(self.reason.value))
        await interaction.response.send_message(msg, ephemeral=True)


# -- persistent views (row found via the message they sit on) ----------------

class MeetingView(ui.View):
    def __init__(self, cog: "OperationsCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @ui.button(label="Check in", emoji="✅", style=discord.ButtonStyle.success,
               custom_id="clubhub:ops_meeting_checkin")
    async def checkin(self, interaction: discord.Interaction, button: ui.Button):
        ok, msg = await self.cog.meeting_checkin_by_message(
            interaction.guild, interaction.user, interaction.message.id)
        await interaction.response.send_message(msg, ephemeral=True)

    @ui.button(label="End meeting", emoji="🏁", style=discord.ButtonStyle.danger,
               custom_id="clubhub:ops_meeting_end")
    async def end(self, interaction: discord.Interaction, button: ui.Button):
        meeting = await self.cog.db.get_meeting_by_message(
            interaction.guild.id, interaction.message.id)
        if not meeting or meeting["status"] != "open":
            await interaction.response.send_message(
                "This meeting is already ended.", ephemeral=True)
            return
        if not self.cog.can_run_meeting(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Committee/Core can end a meeting.", ephemeral=True)
            return
        await interaction.response.send_modal(
            MeetingEndModal(self.cog, meeting["id"]))


class TaskView(ui.View):
    def __init__(self, cog: "OperationsCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @ui.button(label="Mark done", emoji="✔️", style=discord.ButtonStyle.success,
               custom_id="clubhub:ops_task_done")
    async def done(self, interaction: discord.Interaction, button: ui.Button):
        task = await self.cog.db.get_task_by_message(
            interaction.guild.id, interaction.message.id)
        if not task:
            await interaction.response.send_message(
                "Task not found.", ephemeral=True)
            return
        ok, msg = await self.cog.complete_task(
            interaction.guild, interaction.user, task["id"])
        await interaction.response.send_message(msg, ephemeral=True)


class PollVoteSelect(ui.Select):
    def __init__(self, cog: "OperationsCog", options: List[str],
                 multi: bool, kind: str):
        self.cog = cog
        super().__init__(
            placeholder=("Vote (anonymous)…" if kind == "election"
                         else "Vote…"),
            min_values=1,
            max_values=max(1, len(options)) if multi else 1,
            options=[discord.SelectOption(label=o[:100], value=str(i))
                     for i, o in enumerate(options[:25])],
            custom_id="clubhub:ops_poll_vote")

    async def callback(self, interaction: discord.Interaction) -> None:
        poll = await self.cog.db.get_poll_by_message(
            interaction.guild.id, interaction.message.id)
        if not poll:
            await interaction.response.send_message(
                "Poll not found.", ephemeral=True)
            return
        ok, msg = await self.cog.cast_vote(
            interaction.guild, interaction.user, poll["id"],
            [int(v) for v in self.values])
        await interaction.response.send_message(msg, ephemeral=True)


class PollView(ui.View):
    """Registered persistently with placeholder options; real poll
    messages get a PollView built from their own options. The select's
    custom_id is what makes old messages work after a restart — but a
    restarted bot rebuilds the view from registration, so option labels
    on pre-restart messages come from Discord's stored components and
    values (indexes) still map correctly."""

    def __init__(self, cog: "OperationsCog",
                 options: Optional[List[str]] = None,
                 multi: bool = False, kind: str = "poll"):
        super().__init__(timeout=None)
        self.cog = cog
        self.add_item(PollVoteSelect(
            cog, options or ["—"], multi, kind))

    @ui.button(label="Close & show results", emoji="🔒",
               style=discord.ButtonStyle.secondary,
               custom_id="clubhub:ops_poll_close", row=1)
    async def close(self, interaction: discord.Interaction, button: ui.Button):
        poll = await self.cog.db.get_poll_by_message(
            interaction.guild.id, interaction.message.id)
        if not poll:
            await interaction.response.send_message(
                "Poll not found.", ephemeral=True)
            return
        ok, msg = await self.cog.close_poll(
            interaction.guild, interaction.user, poll["id"])
        await interaction.response.send_message(msg, ephemeral=True)


class AnnouncementView(ui.View):
    def __init__(self, cog: "OperationsCog"):
        super().__init__(timeout=None)
        self.cog = cog

    async def _row(self, interaction: discord.Interaction):
        return await self.cog.db.get_announcement_by_message(
            interaction.guild.id, interaction.message.id)

    @ui.button(label="Approve & post", emoji="✅",
               style=discord.ButtonStyle.success,
               custom_id="clubhub:ops_ann_approve")
    async def approve(self, interaction: discord.Interaction, button: ui.Button):
        row = await self._row(interaction)
        if not row:
            await interaction.response.send_message(
                "Draft not found.", ephemeral=True)
            return
        ok, msg = await self.cog.approve_announcement(
            interaction.guild, interaction.user, row["id"],
            confirm_everyone=False)
        if msg.startswith("CONFIRM_EVERYONE:"):
            # Two-step safety: drafter asked for @everyone; approver must
            # explicitly confirm the ping in a second, separate action.
            view = ConfirmEveryoneView(self.cog, row["id"])
            await interaction.response.send_message(
                "⚠️ This draft asks to ping **@everyone**. "
                "Confirm the ping, or approve without it.",
                view=view, ephemeral=True)
            return
        await interaction.response.send_message(msg, ephemeral=True)

    @ui.button(label="Reject", emoji="✖️", style=discord.ButtonStyle.danger,
               custom_id="clubhub:ops_ann_reject")
    async def reject(self, interaction: discord.Interaction, button: ui.Button):
        row = await self._row(interaction)
        if not row:
            await interaction.response.send_message(
                "Draft not found.", ephemeral=True)
            return
        if not self.cog.can_approve_announcement(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Core Committee/Admin can decide announcements.",
                ephemeral=True)
            return
        await interaction.response.send_modal(
            RejectModal(self.cog, row["id"]))

    @ui.button(label="Edit draft", emoji="✏️",
               style=discord.ButtonStyle.secondary,
               custom_id="clubhub:ops_ann_edit")
    async def edit(self, interaction: discord.Interaction, button: ui.Button):
        row = await self._row(interaction)
        if not row:
            await interaction.response.send_message(
                "Draft not found.", ephemeral=True)
            return
        modal = AnnouncementModal(self.cog, announcement_id=row["id"])
        modal.ann_title.default = row["title"]
        modal.body.default = row["body"]
        await interaction.response.send_modal(modal)


class ConfirmEveryoneView(ui.View):
    """Ephemeral second step; not persistent (approver is present)."""

    def __init__(self, cog: "OperationsCog", announcement_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.announcement_id = announcement_id

    @ui.button(label="Yes, ping @everyone", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: ui.Button):
        ok, msg = await self.cog.approve_announcement(
            interaction.guild, interaction.user, self.announcement_id,
            confirm_everyone=True)
        await interaction.response.send_message(msg, ephemeral=True)

    @ui.button(label="Approve without ping", style=discord.ButtonStyle.success)
    async def no(self, interaction: discord.Interaction, button: ui.Button):
        ok, msg = await self.cog.approve_announcement(
            interaction.guild, interaction.user, self.announcement_id,
            confirm_everyone=False, skip_everyone=True)
        await interaction.response.send_message(msg, ephemeral=True)


class OperationsCog(commands.Cog, name="Operations"):
    """Meetings, tasks, polls/elections, announcements, budget, booking,
    resources. Role gates: Committee does the work, Core/Admin approve
    and see money, everyone browses resources and votes in open polls."""

    def __init__(self, bot: "ClubHubBot"):
        self.bot = bot
        self.config = bot.config
        self.db = bot.db
        self.cfg = bot.config.operations
        self.tz = ZoneInfo(self.cfg.timezone)
        if self.cfg.enabled:
            self.ops_worker.start()

    def cog_unload(self) -> None:
        self.ops_worker.cancel()

    # -- helpers -----------------------------------------------------------

    def _resolve_channel(self, guild, ref) -> Optional[Any]:
        if ref is None:
            return None
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            return guild.get_channel(int(ref))
        name = str(ref).lower().lstrip("#")
        return discord.utils.find(
            lambda c: c.name.lower() == name,
            getattr(guild, "text_channels", []) or [])

    def _has_role(self, member: Any, refs: Sequence[Union[str, int]]) -> bool:
        wanted = {_norm(r) for r in refs}
        return any(
            _norm(getattr(r, "name", "")) in wanted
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
        return (self.is_core(member)
                or self._has_role(member, [self.cfg.committee_role]))

    # Named gates (single place to audit who may do what)
    def can_run_meeting(self, member): return self.is_committee(member)
    def can_manage_tasks(self, member): return self.is_committee(member)
    def can_create_poll(self, member): return self.is_committee(member)
    def can_draft_announcement(self, member): return self.is_committee(member)
    def can_approve_announcement(self, member): return self.is_core(member)
    def can_add_budget(self, member): return self.is_committee(member)
    def can_view_budget(self, member): return self.is_core(member)
    def can_book(self, member): return self.is_committee(member)
    def can_manage_items(self, member): return self.is_core(member)
    def can_add_resource(self, member): return self.is_committee(member)

    async def _bot_log(self, guild, text: str) -> None:
        channel = self._resolve_channel(
            guild, self.config.channels.bot_log_channel)
        if channel is None:
            logger.info("ops: %s", text)
            return
        try:
            await channel.send(text[:1900])
        except Exception as e:
            logger.warning(f"ops bot-log send failed: {e}")

    def _embed(self, title: str, description: str = "") -> discord.Embed:
        return discord.Embed(
            title=title, description=description[:4000],
            color=self.config.community.branding.color)

    def _fmt_local(self, iso: Optional[str]) -> str:
        if not iso:
            return "—"
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return iso
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(self.tz).strftime("%d %b %Y, %I:%M %p")

    # -- meetings ------------------------------------------------------------

    async def start_meeting(self, guild, member, title, agenda="",
                            channel=None) -> Tuple[bool, str]:
        if not self.can_run_meeting(member):
            return False, "⛔ Only Committee/Core can start a meeting."
        meeting_id = await self.db.create_meeting(
            guild.id, title.strip()[:200], agenda.strip(), member.id,
            getattr(member, "display_name", ""),
            channel_id=getattr(channel, "id", None))
        if channel is not None:
            embed = self._embed(
                f"🤝 Meeting #{meeting_id}: {title}",
                (f"**Agenda**\n{agenda}\n\n" if agenda else "")
                + "Tap **Check in** to mark attendance. "
                  "Minutes go to the meeting-notes channel when ended.")
            try:
                message = await channel.send(embed=embed, view=MeetingView(self))
                await self.db.set_meeting_message(
                    guild.id, meeting_id, channel.id, message.id)
            except Exception as e:
                logger.warning(f"Meeting post failed: {e}")
        return True, f"🤝 Meeting **#{meeting_id}** started: {title}"

    async def meeting_checkin(self, guild, member, meeting_id) -> Tuple[bool, str]:
        meeting = await self.db.get_meeting(guild.id, meeting_id)
        if not meeting:
            return False, "Meeting not found."
        if meeting["status"] != "open":
            return False, "This meeting has ended."
        added = await self.db.record_meeting_attendance(
            meeting_id, member.id, getattr(member, "display_name", ""))
        return True, ("✅ Checked in." if added
                      else "You're already checked in.")

    async def meeting_checkin_by_message(self, guild, member, message_id):
        meeting = await self.db.get_meeting_by_message(guild.id, message_id)
        if not meeting:
            return False, "Meeting not found."
        return await self.meeting_checkin(guild, member, meeting["id"])

    def parse_action_lines(self, text: str) -> List[Tuple[str, Optional[int], Optional[str]]]:
        """'task | owner-id-or-@mention | YYYY-MM-DD' per line."""
        actions = []
        for line in (text or "").splitlines():
            if not line.strip():
                continue
            parts = [p.strip() for p in line.split("|")]
            title = parts[0]
            owner = None
            deadline = None
            if len(parts) > 1:
                match = re.search(r"\d+", parts[1])
                if match:
                    owner = int(match.group())
            if len(parts) > 2 and parts[2]:
                parsed = parse_local_datetime(parts[2], self.tz)
                deadline = parsed.isoformat() if parsed else None
            actions.append((title, owner, deadline))
        return actions

    async def finish_meeting(self, guild, member, meeting_id, notes="",
                             decisions="", action_lines="") -> Tuple[bool, str]:
        if not self.can_run_meeting(member):
            return False, "⛔ Only Committee/Core can end a meeting."
        meeting = await self.db.get_meeting(guild.id, meeting_id)
        if not meeting:
            return False, "Meeting not found."
        if not await self.db.end_meeting(guild.id, meeting_id, notes, decisions):
            return False, "This meeting was already ended."
        attendance = await self.db.get_meeting_attendance(meeting_id)
        created_tasks = []
        skipped = []
        for title, owner_id, deadline in self.parse_action_lines(action_lines):
            owner = guild.get_member(owner_id) if owner_id else None
            if owner is None or not self.is_committee(owner):
                skipped.append(title)
                continue
            task_id = await self.db.create_task(
                guild.id, title, owner.id, member.id,
                assignee_name=getattr(owner, "display_name", ""),
                deadline=deadline, meeting_id=meeting_id)
            created_tasks.append((task_id, title, owner))
        minutes = self.build_minutes(
            meeting, attendance, notes, decisions, created_tasks)
        posted = await self._post_minutes(guild, meeting_id, minutes)
        msg = f"🏁 Meeting **#{meeting_id}** ended. {len(attendance)} attended."
        if created_tasks:
            msg += f" {len(created_tasks)} action item(s) added to the task board."
        if skipped:
            msg += (" ⚠️ Skipped (owner missing/not Committee): "
                    + "; ".join(skipped))
        if not posted:
            msg += (f" ⚠️ Minutes channel "
                    f"#{self.cfg.meeting_notes_channel} not found — "
                    "minutes are saved in the DB.")
        return True, msg

    def build_minutes(self, meeting, attendance, notes, decisions,
                      created_tasks) -> str:
        names = ", ".join(a["user_name"] or str(a["user_id"])
                          for a in attendance) or "—"
        lines = [
            f"📝 **Minutes — Meeting #{meeting['id']}: {meeting['title']}**",
            f"Date: {self._fmt_local(meeting['started_at'])}",
            f"Attendees ({len(attendance)}): {names}",
        ]
        if meeting.get("agenda"):
            lines.append(f"\n**Agenda**\n{meeting['agenda']}")
        if decisions.strip():
            lines.append(f"\n**Decisions**\n{decisions.strip()}")
        if notes.strip():
            lines.append(f"\n**Notes**\n{notes.strip()}")
        if created_tasks:
            lines.append("\n**Action items**")
            for task_id, title, owner in created_tasks:
                lines.append(f"• #{task_id} {title} — <@{owner.id}>")
        return "\n".join(lines)

    async def _post_minutes(self, guild, meeting_id, minutes: str) -> bool:
        channel = self._resolve_channel(guild, self.cfg.meeting_notes_channel)
        if channel is None:
            logger.warning("Meeting notes channel %r not found in guild %s",
                           self.cfg.meeting_notes_channel, guild.id)
            return False
        try:
            message = await channel.send(minutes[:1900])
            await self.db.set_meeting_minutes_message(
                guild.id, meeting_id, channel.id, message.id)
            return True
        except Exception as e:
            logger.warning(f"Minutes post failed: {e}")
            return False

    # -- tasks -----------------------------------------------------------------

    async def create_task(self, guild, member, title, assignee,
                          deadline_text="", description="",
                          channel=None) -> Tuple[bool, str]:
        if not self.can_manage_tasks(member):
            return False, "⛔ Only Committee/Core can create tasks."
        if assignee is None or not self.is_committee(assignee):
            return False, ("⛔ Tasks can only be assigned to Committee "
                           "members (or Admin/Core).")
        deadline = None
        if deadline_text.strip():
            parsed = parse_local_datetime(deadline_text, self.tz)
            if parsed is None:
                return False, "⚠️ Deadline must look like `2026-12-25` or `2026-12-25 18:00`."
            deadline = parsed.isoformat()
        task_id = await self.db.create_task(
            guild.id, title.strip()[:200], assignee.id, member.id,
            assignee_name=getattr(assignee, "display_name", ""),
            description=description.strip(), deadline=deadline)
        if channel is not None:
            embed = self._embed(
                f"📌 Task #{task_id}: {title}",
                f"Owner: <@{assignee.id}>\n"
                f"Deadline: {self._fmt_local(deadline)}\n{description}")
            try:
                message = await channel.send(embed=embed, view=TaskView(self))
                await self.db.set_task_message(guild.id, task_id, message.id)
            except Exception as e:
                logger.warning(f"Task post failed: {e}")
        return True, (f"📌 Task **#{task_id}** assigned to "
                      f"<@{assignee.id}> (deadline {self._fmt_local(deadline)}).")

    async def complete_task(self, guild, member, task_id) -> Tuple[bool, str]:
        task = await self.db.get_task(guild.id, task_id)
        if not task:
            return False, "Task not found."
        if member.id != task["assignee_id"] and not self.is_core(member):
            return False, "⛔ Only the assignee (or Core/Admin) can complete this task."
        if not await self.db.set_task_status(guild.id, task_id, "done", member.id):
            return False, "Task is already done."
        return True, f"✔️ Task **#{task_id}** done: {task['title']}"

    async def set_task_status(self, guild, member, task_id, status) -> Tuple[bool, str]:
        if status not in ("todo", "doing", "done"):
            return False, "Status must be todo, doing, or done."
        if status == "done":
            return await self.complete_task(guild, member, task_id)
        task = await self.db.get_task(guild.id, task_id)
        if not task:
            return False, "Task not found."
        if member.id != task["assignee_id"] and not self.is_core(member):
            return False, "⛔ Only the assignee (or Core/Admin) can update this task."
        await self.db.set_task_status(guild.id, task_id, status, member.id)
        return True, f"Task **#{task_id}** → {status}."

    def format_tasks(self, tasks, heading: str) -> str:
        if not tasks:
            return f"**{heading}**\nNothing here. 🎉"
        lines = [f"**{heading}**"]
        for t in tasks[:25]:
            lines.append(
                f"• #{t['id']} [{t['status']}] {t['title']} — "
                f"<@{t['assignee_id']}> · due {self._fmt_local(t['deadline'])}")
        return "\n".join(lines)

    async def run_overdue_nudges(self, guild, today: Optional[date] = None) -> int:
        """DM each overdue assignee at most once per task per day."""
        if not self.cfg.task_overdue_nudge_enabled:
            return 0
        today = today or datetime.now(self.tz).date()
        now_iso = datetime.now(timezone.utc).isoformat()
        overdue = await self.db.list_tasks(guild.id, overdue_before=now_iso)
        sent = 0
        for task in overdue:
            if not await self.db.claim_task_nudge(
                    guild.id, task["id"], today.isoformat()):
                continue
            member = guild.get_member(task["assignee_id"])
            if member is None:
                continue
            try:
                await member.send(
                    f"⏰ Overdue task **#{task['id']}**: {task['title']} "
                    f"(was due {self._fmt_local(task['deadline'])}). "
                    "Update it with `!task_status` or mark it done.")
                sent += 1
            except Exception as e:
                logger.warning(f"Overdue nudge DM failed: {e}")
        if overdue and self.cfg.task_summary_channel:
            channel = self._resolve_channel(guild, self.cfg.task_summary_channel)
            if channel is not None and sent:
                try:
                    await channel.send(self.format_tasks(
                        overdue, "⏰ Overdue tasks")[:1900])
                except Exception as e:
                    logger.warning(f"Task summary post failed: {e}")
        return sent

    # -- polls & elections -------------------------------------------------------

    async def create_poll(self, guild, member, question, options,
                          kind="poll", multi_choice=False,
                          hide_results=True, allow_vote_change=None,
                          eligible_role=None, closes_text="",
                          channel=None) -> Tuple[bool, str]:
        if not self.can_create_poll(member):
            return False, "⛔ Only Committee/Core can create polls/elections."
        options = [o for o in options if o.strip()]
        if len(options) < 2:
            return False, "⚠️ A poll needs at least 2 options."
        if kind == "election":
            multi_choice = False
            hide_results = True  # no interim results, ever, for elections
            if allow_vote_change is None:
                allow_vote_change = self.cfg.election_allow_vote_change
            if eligible_role is None:
                eligible_role = str(self.cfg.election_eligible_role)
        elif allow_vote_change is None:
            allow_vote_change = self.cfg.poll_allow_vote_change
        closes_at = None
        if closes_text.strip():
            parsed = parse_local_datetime(closes_text, self.tz)
            if parsed is None:
                return False, "⚠️ Close time must look like `2026-12-25 18:00`."
            closes_at = parsed.isoformat()
        poll_id = await self.db.create_poll(
            guild.id, kind, question.strip()[:300], options, member.id,
            multi_choice=multi_choice, hide_results=hide_results,
            allow_vote_change=allow_vote_change,
            eligible_role=eligible_role, closes_at=closes_at,
            channel_id=getattr(channel, "id", None))
        if channel is not None:
            label = "🗳️ Election" if kind == "election" else "📊 Poll"
            extra = ""
            if kind == "election":
                extra = (f"\nEligible voters: **{eligible_role}**. "
                         "Voting is anonymous; results stay hidden "
                         "until the election closes.")
            elif hide_results:
                extra = "\nResults stay hidden until the poll closes."
            embed = self._embed(
                f"{label} #{poll_id}: {question}",
                "\n".join(f"• {o}" for o in options) + extra
                + (f"\nCloses: {self._fmt_local(closes_at)}" if closes_at else ""))
            try:
                message = await channel.send(
                    embed=embed,
                    view=PollView(self, options, multi_choice, kind))
                await self.db.set_poll_message(
                    guild.id, poll_id, channel.id, message.id)
            except Exception as e:
                logger.warning(f"Poll post failed: {e}")
        return True, f"{'🗳️ Election' if kind == 'election' else '📊 Poll'} **#{poll_id}** created."

    def _eligible(self, member, poll) -> bool:
        role = poll.get("eligible_role")
        if not role:
            return True
        return self._has_role(member, [role]) or self.is_admin(member)

    async def cast_vote(self, guild, member, poll_id,
                        choices: Sequence[int]) -> Tuple[bool, str]:
        poll = await self.db.get_poll(guild.id, poll_id)
        if not poll:
            return False, "Poll not found."
        if poll["status"] != "open":
            return False, "Voting is closed."
        if poll["closes_at"] and poll["closes_at"] <= datetime.now(timezone.utc).isoformat():
            return False, "Voting has closed (deadline passed)."
        if not self._eligible(member, poll):
            return False, (f"⛔ Only **{poll['eligible_role']}** members "
                           "can vote in this election.")
        options = json.loads(poll["options_json"])
        choices = sorted({int(c) for c in choices})
        if not choices or any(c < 0 or c >= len(options) for c in choices):
            return False, "⚠️ Pick a valid option."
        if not poll["multi_choice"] and len(choices) > 1:
            return False, "⚠️ Pick exactly one option."
        already = await self.db.has_voted(poll_id, member.id)
        if already and not poll["allow_vote_change"]:
            return False, "You've already voted, and votes can't be changed here."
        key = voter_key(self.config.discord_token, guild.id, poll_id, member.id)
        first = await self.db.record_ballot(poll_id, member.id, key, choices)
        picked = ", ".join(options[c] for c in choices)
        verb = "Vote recorded" if first else "Vote updated"
        return True, f"🗳️ {verb} (anonymous): **{picked}**"

    async def poll_results_text(self, guild, member, poll_id) -> Tuple[bool, str]:
        poll = await self.db.get_poll(guild.id, poll_id)
        if not poll:
            return False, "Poll not found."
        if poll["status"] == "open" and poll["hide_results"]:
            # Hidden from everyone, creator included.
            turnout = await self.db.get_poll_turnout(poll_id)
            return True, (f"🔒 Results are hidden until close. "
                          f"Turnout so far: **{turnout}** voter(s).")
        counts = await self.db.get_poll_counts(
            poll_id, len(json.loads(poll["options_json"])))
        turnout = await self.db.get_poll_turnout(poll_id)
        return True, format_poll_results(poll, counts, turnout)

    async def close_poll(self, guild, member, poll_id,
                         system: bool = False) -> Tuple[bool, str]:
        poll = await self.db.get_poll(guild.id, poll_id)
        if not poll:
            return False, "Poll not found."
        if not system and not (self.is_core(member)
                               or member.id == poll["created_by_id"]):
            return False, "⛔ Only the creator or Core/Admin can close this."
        if not await self.db.claim_poll_close(guild.id, poll_id):
            return False, "Already closed."
        poll = await self.db.get_poll(guild.id, poll_id)
        counts = await self.db.get_poll_counts(
            poll_id, len(json.loads(poll["options_json"])))
        turnout = await self.db.get_poll_turnout(poll_id)
        label = "🗳️ Election" if poll["kind"] == "election" else "📊 Poll"
        text = (f"{label} **#{poll_id} closed**\n"
                + format_poll_results(poll, counts, turnout))
        channel = None
        if poll.get("channel_id"):
            channel = guild.get_channel(poll["channel_id"])
        if channel is not None:
            try:
                await channel.send(text[:1900])
            except Exception as e:
                logger.warning(f"Poll results post failed: {e}")
        return True, text

    # -- announcement approval ---------------------------------------------------

    async def draft_announcement(self, guild, member, title, body,
                                 target=None, mention_everyone=False) -> Tuple[bool, str]:
        if not self.cfg.announcement_approval_enabled:
            return False, (
                "Announcement approval is off (operations."
                "announcement_approval_enabled) — Core/HR/Event Management "
                "post directly; @everyone is controlled by Discord role "
                "permissions.")
        if not self.can_draft_announcement(member):
            return False, "⛔ Only Committee/Core can draft announcements."
        approval_channel = self._resolve_channel(
            guild, self.cfg.announcement_approval_channel)
        if approval_channel is None:
            logger.warning("Announcement approval channel %r missing in guild %s",
                           self.cfg.announcement_approval_channel, guild.id)
            return False, (
                f"⚠️ Approval channel #{self.cfg.announcement_approval_channel} "
                "doesn't exist yet — ask an admin to create it (private, "
                "Core/Admin). Draft not saved.")
        target = target or str(self.cfg.announcement_default_target)
        ann_id = await self.db.create_announcement(
            guild.id, title.strip()[:200], body.strip(), target,
            mention_everyone, member.id,
            getattr(member, "display_name", ""))
        embed = self._embed(
            f"📣 Announcement draft #{ann_id}: {title}",
            body[:3500]
            + f"\n\n— drafted by <@{member.id}> · target: #{target}"
            + ("\n⚠️ Drafter requested an **@everyone** ping "
               "(approver must confirm)." if mention_everyone else ""))
        try:
            message = await approval_channel.send(
                embed=embed, view=AnnouncementView(self))
            await self.db.set_announcement_approval_message(
                guild.id, ann_id, approval_channel.id, message.id)
        except Exception as e:
            logger.warning(f"Approval post failed: {e}")
            return False, "⚠️ Couldn't post the draft for approval (permissions?)."
        return True, (f"📣 Draft **#{ann_id}** sent for Core approval in "
                      f"#{approval_channel.name}.")

    async def edit_announcement(self, guild, member, announcement_id,
                                title, body) -> Tuple[bool, str]:
        row = await self.db.get_announcement(guild.id, announcement_id)
        if not row:
            return False, "Draft not found."
        if member.id != row["drafter_id"] and not self.is_core(member):
            return False, "⛔ Only the drafter or Core/Admin can edit this draft."
        if not await self.db.update_announcement_draft(
                guild.id, announcement_id, title.strip(), body.strip()):
            return False, "Draft is no longer pending."
        return True, f"✏️ Draft **#{announcement_id}** updated."

    async def approve_announcement(self, guild, member, announcement_id,
                                   confirm_everyone=False,
                                   skip_everyone=False) -> Tuple[bool, str]:
        if not self.can_approve_announcement(member):
            return False, "⛔ Only Core Committee/Admin can approve announcements."
        row = await self.db.get_announcement(guild.id, announcement_id)
        if not row:
            return False, "Draft not found."
        if row["status"] != "pending":
            return False, f"Draft already {row['status']}."
        if (member.id == row["drafter_id"]
                and not self.cfg.announcement_allow_self_approval):
            return False, "⛔ Self-approval is disabled — another Core member must approve."
        if row["mention_everyone"] and not confirm_everyone and not skip_everyone:
            return False, "CONFIRM_EVERYONE: approver must confirm the ping."
        target = self._resolve_channel(guild, row["target_channel"])
        if target is None:
            return False, (f"⚠️ Target channel #{row['target_channel']} "
                           "not found — draft left pending.")
        if not await self.db.decide_announcement(
                guild.id, announcement_id, "approved", member.id):
            return False, "Draft was already decided."
        ping = bool(row["mention_everyone"]) and confirm_everyone
        embed = self._embed(f"📣 {row['title']}", row["body"])
        try:
            message = await target.send(
                content="@everyone" if ping else None,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(
                    everyone=ping, users=False, roles=False))
        except Exception as e:
            logger.warning(f"Announcement post failed: {e}")
            await self._bot_log(
                guild, f"⚠️ Announcement #{announcement_id} approved by "
                       f"<@{member.id}> but posting to "
                       f"#{row['target_channel']} failed: {e}")
            return False, "Approved, but posting failed — check bot permissions."
        await self.db.mark_announcement_posted(
            guild.id, announcement_id, target.id, message.id)
        await self._bot_log(
            guild, f"📣 Announcement #{announcement_id} '{row['title']}' "
                   f"drafted by <@{row['drafter_id']}>, approved by "
                   f"<@{member.id}>, posted to #{target.name}"
                   + (" with @everyone" if ping else "") + ".")
        return True, f"✅ Announcement **#{announcement_id}** posted to #{target.name}."

    async def reject_announcement(self, guild, member, announcement_id,
                                  reason) -> Tuple[bool, str]:
        if not self.can_approve_announcement(member):
            return False, "⛔ Only Core Committee/Admin can reject announcements."
        row = await self.db.get_announcement(guild.id, announcement_id)
        if not row:
            return False, "Draft not found."
        if not await self.db.decide_announcement(
                guild.id, announcement_id, "rejected", member.id, reason):
            return False, "Draft was already decided."
        drafter = guild.get_member(row["drafter_id"])
        if drafter is not None:
            try:
                await drafter.send(
                    f"📣 Your announcement draft **#{announcement_id}** "
                    f"('{row['title']}') was rejected by "
                    f"{getattr(member, 'display_name', 'Core')}.\n"
                    f"Reason: {reason}")
            except Exception as e:
                logger.warning(f"Reject DM failed: {e}")
        await self._bot_log(
            guild, f"📣 Announcement #{announcement_id} rejected by "
                   f"<@{member.id}>: {reason}")
        return True, f"✖️ Draft **#{announcement_id}** rejected; drafter notified."

    # -- budget --------------------------------------------------------------------

    def _canonical_category(self, category: str) -> Optional[str]:
        for known in self.cfg.budget_categories:
            if _norm(known) == _norm(category):
                return known
        return None

    async def add_budget(self, guild, member, kind, amount_text, category,
                         note="", entry_date="") -> Tuple[bool, str]:
        if not self.can_add_budget(member):
            return False, "⛔ Only Committee/Core can add budget entries."
        if kind not in ("income", "expense"):
            return False, "Kind must be income or expense."
        paisa = parse_amount_paisa(amount_text)
        if paisa is None:
            return False, "⚠️ Amount must be a positive number, e.g. `1250` or `1250.50`."
        canonical = self._canonical_category(category)
        if canonical is None:
            return False, ("⚠️ Category must be one of: "
                           + ", ".join(self.cfg.budget_categories))
        if entry_date.strip():
            try:
                parsed_date = date.fromisoformat(entry_date.strip())
            except ValueError:
                return False, "⚠️ Date must look like `2026-12-16`."
        else:
            parsed_date = datetime.now(self.tz).date()
        entry_id = await self.db.add_budget_entry(
            guild.id, kind, paisa, canonical, note.strip(),
            parsed_date.isoformat(), member.id,
            getattr(member, "display_name", ""))
        return True, (f"💰 Entry **#{entry_id}**: {kind} "
                      f"{format_bdt(paisa)} ({canonical}) "
                      f"on {parsed_date.isoformat()}.")

    async def budget_summary_text(self, guild, member,
                                  month: str = "") -> Tuple[bool, str]:
        if not self.can_view_budget(member):
            return False, "⛔ Budget is viewable by Core Committee/Admin only."
        month = month.strip()
        if month and not re.fullmatch(r"\d{4}-\d{2}", month):
            return False, "⚠️ Month must look like `2026-12`."
        entries = await self.db.list_budget_entries(guild.id, month or None)
        totals = budget_totals(entries)
        heading = f"💰 Budget — {month}" if month else "💰 Budget — all time"
        lines = [
            f"**{heading}**",
            f"Income: **{format_bdt(totals['income_paisa'])}** · "
            f"Expenses: **{format_bdt(totals['expense_paisa'])}** · "
            f"Balance: **{format_bdt(totals['balance_paisa'])}**",
        ]
        for category, net in sorted(totals["by_category"].items()):
            lines.append(f"• {category}: {format_bdt(net)}")
        recent = [e for e in entries if e["voided_by_id"] is None][-10:]
        if recent:
            lines.append("\n**Recent entries**")
            for e in recent:
                sign = "+" if e["kind"] == "income" else "-"
                lines.append(
                    f"• #{e['id']} {e['entry_date']} {sign}"
                    f"{format_bdt(e['amount_paisa'])} {e['category']}"
                    + (f" — {e['note']}" if e["note"] else ""))
        return True, "\n".join(lines)

    async def void_budget(self, guild, member, entry_id,
                          reason) -> Tuple[bool, str]:
        if not self.is_core(member):
            return False, "⛔ Only Core Committee/Admin can void entries."
        if not await self.db.void_budget_entry(
                guild.id, entry_id, member.id, reason.strip()):
            return False, "Entry not found or already voided."
        await self._bot_log(
            guild, f"💰 Budget entry #{entry_id} voided by <@{member.id}>: {reason}")
        return True, f"🚫 Entry **#{entry_id}** voided (kept in the log)."

    async def budget_csv_text(self, guild, member) -> Tuple[bool, str]:
        if not self.can_view_budget(member):
            return False, "⛔ Budget is viewable by Core Committee/Admin only."
        entries = await self.db.list_budget_entries(guild.id, limit=5000)
        return True, budget_csv(entries)

    # -- booking ---------------------------------------------------------------------

    async def add_item(self, guild, member, name, kind="equipment",
                       description="") -> Tuple[bool, str]:
        if not self.can_manage_items(member):
            return False, "⛔ Only Core Committee/Admin can manage inventory."
        if kind not in ("equipment", "room"):
            return False, "Kind must be equipment or room."
        if await self.db.find_bookable_item(guild.id, name.strip()):
            return False, f"⚠️ '{name}' already exists."
        item_id = await self.db.add_bookable_item(
            guild.id, name.strip()[:100], kind, description.strip(), member.id)
        return True, f"🎒 Added {kind} **#{item_id} {name.strip()}**."

    async def remove_item(self, guild, member, item_id) -> Tuple[bool, str]:
        if not self.can_manage_items(member):
            return False, "⛔ Only Core Committee/Admin can manage inventory."
        if not await self.db.deactivate_bookable_item(guild.id, item_id):
            return False, "Item not found or already removed."
        return True, f"🎒 Item **#{item_id}** removed from booking."

    async def book(self, guild, member, item_ref, start_text, end_text,
                   purpose="") -> Tuple[bool, str]:
        if not self.can_book(member):
            return False, "⛔ Only Committee/Core can book equipment/rooms."
        item = None
        if str(item_ref).isdigit():
            item = await self.db.get_bookable_item(guild.id, int(item_ref))
            if item and not item["active"]:
                item = None
        else:
            item = await self.db.find_bookable_item(guild.id, str(item_ref))
        if item is None:
            return False, "⚠️ Item not found — see `!items`."
        start = parse_local_datetime(start_text, self.tz)
        end = parse_local_datetime(end_text, self.tz)
        if start is None or end is None:
            return False, ("⚠️ Times must look like `2026-12-20 10:00` "
                           "(Asia/Dhaka).")
        if end <= start:
            return False, "⚠️ End must be after start."
        conflict = await self.db.find_booking_conflict(
            guild.id, item["id"], start.isoformat(), end.isoformat())
        if conflict:
            return False, (
                f"⛔ **{item['name']}** is already booked by "
                f"<@{conflict['user_id']}> "
                f"{self._fmt_local(conflict['start_at'])} → "
                f"{self._fmt_local(conflict['end_at'])}.")
        booking_id = await self.db.create_booking(
            guild.id, item["id"], member.id,
            getattr(member, "display_name", ""),
            start.isoformat(), end.isoformat(), purpose.strip())
        return True, (f"🎒 Booked **{item['name']}** (#{booking_id}) "
                      f"{self._fmt_local(start.isoformat())} → "
                      f"{self._fmt_local(end.isoformat())}.")

    async def cancel_booking(self, guild, member, booking_id) -> Tuple[bool, str]:
        booking = await self.db.get_booking(guild.id, booking_id)
        if not booking or booking["status"] != "active":
            return False, "Booking not found or already cancelled."
        if member.id != booking["user_id"] and not self.is_core(member):
            return False, "⛔ Only the booker (or Core/Admin) can cancel this."
        await self.db.cancel_booking(guild.id, booking_id)
        return True, f"🎒 Booking **#{booking_id}** cancelled."

    async def run_booking_reminders(self, guild) -> int:
        now = datetime.now(timezone.utc)
        window_end = now + timedelta(minutes=self.cfg.booking_reminder_minutes)
        claimed = await self.db.claim_booking_reminders(
            now.isoformat(), window_end.isoformat())
        sent = 0
        for booking in claimed:
            if booking["guild_id"] != guild.id:
                continue
            member = guild.get_member(booking["user_id"])
            if member is None:
                continue
            try:
                await member.send(
                    f"🎒 Reminder: **{booking['item_name']}** booked "
                    f"{self._fmt_local(booking['start_at'])} → "
                    f"{self._fmt_local(booking['end_at'])}"
                    + (f" ({booking['purpose']})" if booking["purpose"] else "")
                    + ".")
                sent += 1
            except Exception as e:
                logger.warning(f"Booking reminder DM failed: {e}")
        return sent

    # -- resources ---------------------------------------------------------------------

    async def add_resource(self, guild, member, title, url, category="General",
                           description="") -> Tuple[bool, str]:
        if not self.can_add_resource(member):
            return False, "⛔ Only Committee/Core can add resources."
        if not valid_resource_url(url):
            return False, "⚠️ URL must start with http:// or https://."
        resource_id = await self.db.add_resource(
            guild.id, title.strip()[:200], url.strip(),
            category.strip()[:50] or "General", description.strip(),
            member.id, getattr(member, "display_name", ""))
        return True, f"📚 Resource **#{resource_id}** added: {title.strip()}"

    async def remove_resource(self, guild, member, resource_id) -> Tuple[bool, str]:
        row = await self.db.get_resource(guild.id, resource_id)
        if not row:
            return False, "Resource not found."
        if member.id != row["added_by_id"] and not self.is_core(member):
            return False, "⛔ Only the adder (or Core/Admin) can remove this."
        await self.db.delete_resource(guild.id, resource_id)
        return True, f"📚 Resource **#{resource_id}** removed."

    def format_resources(self, rows, heading="📚 Resources") -> str:
        if not rows:
            return f"**{heading}**\nNothing found."
        lines = [f"**{heading}**"]
        for r in rows[:25]:
            lines.append(
                f"• #{r['id']} [{r['category']}] [{r['title']}]({r['url']})"
                + (f" — {r['description']}" if r["description"] else ""))
        return "\n".join(lines)

    # -- worker ---------------------------------------------------------------------------

    @tasks.loop(minutes=5)
    async def ops_worker(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        for poll in await self.db.get_due_polls(now_iso):
            guild = self.bot.get_guild(poll["guild_id"])
            if guild is not None:
                await self.close_poll(guild, None, poll["id"], system=True)
        for guild in self.bot.guilds:
            await self.run_booking_reminders(guild)
            await self.run_overdue_nudges(guild)

    @ops_worker.before_loop
    async def before_ops_worker(self) -> None:
        await self.bot.wait_until_ready()

    # -- commands (prefix; slash mirrors for the modal/search flows) -------------

    async def _reply(self, ctx, result: Tuple[bool, str]) -> None:
        await ctx.send(result[1][:1900])

    @commands.command(name="meeting_start")
    async def meeting_start_cmd(self, ctx, *, text: str = ""):
        """!meeting_start Title ; agenda item 1, item 2"""
        title, _, agenda = text.partition(";")
        if not title.strip():
            await ctx.send("Usage: `!meeting_start Title ; agenda`")
            return
        await self._reply(ctx, await self.start_meeting(
            ctx.guild, ctx.author, title, agenda.strip(), channel=ctx.channel))

    @commands.command(name="meeting_checkin")
    async def meeting_checkin_cmd(self, ctx, meeting_id: int):
        await self._reply(ctx, await self.meeting_checkin(
            ctx.guild, ctx.author, meeting_id))

    @commands.command(name="meeting_end")
    async def meeting_end_cmd(self, ctx, meeting_id: int, *, text: str = ""):
        """!meeting_end 3 decisions text (or use the End button for the
        full minutes modal with notes + action items)."""
        await self._reply(ctx, await self.finish_meeting(
            ctx.guild, ctx.author, meeting_id, decisions=text))

    @commands.command(name="meetings")
    async def meetings_cmd(self, ctx):
        rows = await self.db.list_meetings(ctx.guild.id, limit=10)
        if not rows:
            await ctx.send("No meetings yet.")
            return
        lines = ["**🤝 Recent meetings**"]
        for m in rows:
            lines.append(f"• #{m['id']} [{m['status']}] {m['title']} — "
                         f"{self._fmt_local(m['started_at'])}")
        await ctx.send("\n".join(lines)[:1900])

    @commands.command(name="task_create")
    async def task_create_cmd(self, ctx, assignee: discord.Member, *,
                              text: str = ""):
        """!task_create @member Title ; 2026-12-25 ; description"""
        parts = [p.strip() for p in text.split(";")]
        if not parts or not parts[0]:
            await ctx.send("Usage: `!task_create @member Title ; YYYY-MM-DD`")
            return
        await self._reply(ctx, await self.create_task(
            ctx.guild, ctx.author, parts[0], assignee,
            deadline_text=parts[1] if len(parts) > 1 else "",
            description=parts[2] if len(parts) > 2 else "",
            channel=ctx.channel))

    @commands.command(name="tasks")
    async def tasks_cmd(self, ctx, scope: str = "mine"):
        scope = scope.lower()
        if scope == "mine":
            rows = await self.db.list_tasks(ctx.guild.id, assignee_id=ctx.author.id)
            heading = "📌 My tasks"
        elif scope == "overdue":
            rows = await self.db.list_tasks(
                ctx.guild.id,
                overdue_before=datetime.now(timezone.utc).isoformat())
            heading = "⏰ Overdue tasks"
        else:
            rows = await self.db.list_tasks(ctx.guild.id)
            heading = "📌 Team tasks"
        rows = [r for r in rows if r["status"] != "done"] or rows
        await ctx.send(self.format_tasks(rows, heading)[:1900])

    @commands.command(name="task_done")
    async def task_done_cmd(self, ctx, task_id: int):
        await self._reply(ctx, await self.complete_task(
            ctx.guild, ctx.author, task_id))

    @commands.command(name="task_status")
    async def task_status_cmd(self, ctx, task_id: int, status: str):
        await self._reply(ctx, await self.set_task_status(
            ctx.guild, ctx.author, task_id, status.lower()))

    @commands.command(name="poll_create", aliases=["poll"])
    async def poll_create_cmd(self, ctx, *, text: str = ""):
        """!poll_create Question? ; Option A | Option B ; 2026-12-25 18:00
        (alias: !poll Question? | Option A | Option B)"""
        parsed = parse_poll_text(text)
        if parsed is None:
            await ctx.send(
                "Usage: `!poll_create Question? ; A | B | C` or "
                "`!poll Question? | A | B`")
            return
        question, options, closes_text = parsed
        await self._reply(ctx, await self.create_poll(
            ctx.guild, ctx.author, question, options,
            closes_text=closes_text, channel=ctx.channel))

    @commands.command(name="election_create", aliases=["election"])
    async def election_create_cmd(self, ctx, *, text: str = ""):
        """!election_create President? ; Alice | Bob ; 2026-12-25 18:00"""
        parsed = parse_poll_text(text)
        if parsed is None:
            await ctx.send(
                "Usage: `!election_create Question? ; A | B` or "
                "`!election President? | Alice | Bob`")
            return
        question, options, closes_text = parsed
        await self._reply(ctx, await self.create_poll(
            ctx.guild, ctx.author, question, options,
            kind="election", closes_text=closes_text,
            channel=ctx.channel))

    @commands.command(name="poll_results")
    async def poll_results_cmd(self, ctx, poll_id: int):
        await self._reply(ctx, await self.poll_results_text(
            ctx.guild, ctx.author, poll_id))

    @commands.command(name="poll_close")
    async def poll_close_cmd(self, ctx, poll_id: int):
        await self._reply(ctx, await self.close_poll(
            ctx.guild, ctx.author, poll_id))

    @commands.command(name="announce")
    async def announce_cmd(self, ctx):
        """Opens the announcement draft modal (Committee)."""
        if not self.cfg.announcement_approval_enabled:
            await ctx.send(
                "Announcement approval is off — Core/HR/Event Management "
                "post directly in #announcements.")
            return
        if not self.can_draft_announcement(ctx.author):
            await ctx.send("⛔ Only Committee/Core can draft announcements.")
            return
        await ctx.send("Use `/announce` for the draft form, or "
                       "`!announce_draft Title ; body ; #channel ; everyone`.")

    @commands.command(name="announce_draft")
    async def announce_draft_cmd(self, ctx, *, text: str = ""):
        parts = [p.strip() for p in text.split(";")]
        if len(parts) < 2:
            await ctx.send("Usage: `!announce_draft Title ; body`")
            return
        await self._reply(ctx, await self.draft_announcement(
            ctx.guild, ctx.author, parts[0], parts[1],
            target=parts[2].lstrip("#") if len(parts) > 2 and parts[2] else None,
            mention_everyone=len(parts) > 3 and parts[3].lower() == "everyone"))

    @app_commands.command(name="announce",
                          description="Draft an announcement for Core approval")
    async def announce_slash(self, interaction: discord.Interaction):
        if not self.cfg.announcement_approval_enabled:
            await interaction.response.send_message(
                "Announcement approval is off — Core/HR/Event Management "
                "post directly in #announcements.", ephemeral=True)
            return
        if not isinstance(interaction.user, discord.Member) or \
                not self.can_draft_announcement(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Committee/Core can draft announcements.",
                ephemeral=True)
            return
        await interaction.response.send_modal(AnnouncementModal(self))

    @commands.command(name="budget_add")
    async def budget_add_cmd(self, ctx, kind: str = "", *, text: str = ""):
        """!budget_add expense 1250 Food team lunch
        (also: !budget_expense 1250 Food team lunch)"""
        parsed = parse_budget_text(text, self.cfg.budget_categories)
        if kind.lower() not in ("income", "expense") or parsed is None:
            await ctx.send(
                "Usage: `!budget_add expense 1250 Food team lunch` or "
                "`!budget_expense 1250 Food team lunch`. Categories: "
                + ", ".join(self.cfg.budget_categories))
            return
        amount, category, note = parsed
        await self._reply(ctx, await self.add_budget(
            ctx.guild, ctx.author, kind.lower(), amount, category, note))

    @commands.command(name="budget_expense")
    async def budget_expense_cmd(self, ctx, *, text: str = ""):
        """!budget_expense 1250 Food team lunch (or 1250 ; Food ; lunch)"""
        parsed = parse_budget_text(text, self.cfg.budget_categories)
        if parsed is None:
            await ctx.send(
                "Usage: `!budget_expense 1250 Food team lunch`. "
                "Categories: " + ", ".join(self.cfg.budget_categories))
            return
        amount, category, note = parsed
        await self._reply(ctx, await self.add_budget(
            ctx.guild, ctx.author, "expense", amount, category, note))

    @commands.command(name="budget_income")
    async def budget_income_cmd(self, ctx, *, text: str = ""):
        """!budget_income 5000 Sponsorship sponsor name"""
        parsed = parse_budget_text(text, self.cfg.budget_categories)
        if parsed is None:
            await ctx.send(
                "Usage: `!budget_income 5000 Sponsorship sponsor name`. "
                "Categories: " + ", ".join(self.cfg.budget_categories))
            return
        amount, category, note = parsed
        await self._reply(ctx, await self.add_budget(
            ctx.guild, ctx.author, "income", amount, category, note))

    @commands.command(name="budget")
    async def budget_cmd(self, ctx, month: str = ""):
        await self._reply(ctx, await self.budget_summary_text(
            ctx.guild, ctx.author, month))

    @app_commands.command(name="budget",
                          description="Budget summary (Core/Admin)")
    @app_commands.describe(month="YYYY-MM (blank = all time)")
    async def budget_slash(self, interaction: discord.Interaction,
                           month: str = ""):
        ok, msg = await self.budget_summary_text(
            interaction.guild, interaction.user, month)
        await interaction.response.send_message(msg[:1900], ephemeral=True)

    @commands.command(name="budget_void")
    async def budget_void_cmd(self, ctx, entry_id: int, *, reason: str = ""):
        await self._reply(ctx, await self.void_budget(
            ctx.guild, ctx.author, entry_id, reason or "no reason given"))

    @commands.command(name="budget_csv")
    async def budget_csv_cmd(self, ctx):
        ok, text = await self.budget_csv_text(ctx.guild, ctx.author)
        if not ok:
            await ctx.send(text)
            return
        await ctx.send(file=discord.File(
            io.BytesIO(text.encode()), filename="clubhub-budget.csv"))

    @commands.command(name="item_add")
    async def item_add_cmd(self, ctx, kind: str, *, name: str = ""):
        """!item_add equipment Camera ; description"""
        item_name, _, description = name.partition(";")
        await self._reply(ctx, await self.add_item(
            ctx.guild, ctx.author, item_name, kind.lower(),
            description.strip()))

    @commands.command(name="item_remove")
    async def item_remove_cmd(self, ctx, item_id: int):
        await self._reply(ctx, await self.remove_item(
            ctx.guild, ctx.author, item_id))

    @commands.command(name="items")
    async def items_cmd(self, ctx):
        rows = await self.db.list_bookable_items(ctx.guild.id)
        if not rows:
            await ctx.send("No equipment/rooms yet — Core can add with "
                           "`!item_add equipment Camera`.")
            return
        lines = ["**🎒 Bookable**"]
        for r in rows:
            lines.append(f"• #{r['id']} [{r['kind']}] {r['name']}"
                         + (f" — {r['description']}" if r["description"] else ""))
        await ctx.send("\n".join(lines)[:1900])

    @commands.command(name="book")
    async def book_cmd(self, ctx, *, text: str = ""):
        """!book Camera ; 2026-12-20 10:00 ; 2026-12-20 12:00 ; purpose"""
        parts = [p.strip() for p in text.split(";")]
        if len(parts) < 3:
            await ctx.send("Usage: `!book Item ; start ; end ; purpose` "
                           "(times Asia/Dhaka)")
            return
        await self._reply(ctx, await self.book(
            ctx.guild, ctx.author, parts[0], parts[1], parts[2],
            purpose=parts[3] if len(parts) > 3 else ""))

    @commands.command(name="bookings")
    async def bookings_cmd(self, ctx):
        rows = await self.db.list_bookings(
            ctx.guild.id,
            upcoming_after=datetime.now(timezone.utc).isoformat())
        if not rows:
            await ctx.send("No upcoming bookings.")
            return
        lines = ["**🎒 Upcoming bookings**"]
        for r in rows[:25]:
            lines.append(
                f"• #{r['id']} {r['item_name']} — <@{r['user_id']}> "
                f"{self._fmt_local(r['start_at'])} → "
                f"{self._fmt_local(r['end_at'])}")
        await ctx.send("\n".join(lines)[:1900])

    @commands.command(name="booking_cancel")
    async def booking_cancel_cmd(self, ctx, booking_id: int):
        await self._reply(ctx, await self.cancel_booking(
            ctx.guild, ctx.author, booking_id))

    @commands.command(name="resource_add")
    async def resource_add_cmd(self, ctx, *, text: str = ""):
        """!resource_add Title ; https://… ; Category ; description"""
        parts = [p.strip() for p in text.split(";")]
        if len(parts) < 2:
            await ctx.send("Usage: `!resource_add Title ; https://… ; Category`")
            return
        await self._reply(ctx, await self.add_resource(
            ctx.guild, ctx.author, parts[0], parts[1],
            category=parts[2] if len(parts) > 2 and parts[2] else "General",
            description=parts[3] if len(parts) > 3 else ""))

    @commands.command(name="resources")
    async def resources_cmd(self, ctx, *, keyword: str = ""):
        rows = await self.db.search_resources(
            ctx.guild.id, keyword=keyword.strip() or None)
        await ctx.send(self.format_resources(rows)[:1900])

    @app_commands.command(name="resources",
                          description="Search the resource library")
    @app_commands.describe(keyword="Keyword or category (blank = all)")
    async def resources_slash(self, interaction: discord.Interaction,
                              keyword: str = ""):
        rows = await self.db.search_resources(
            interaction.guild.id, keyword=keyword.strip() or None)
        await interaction.response.send_message(
            self.format_resources(rows)[:1900], ephemeral=True)

    @commands.command(name="resource_remove")
    async def resource_remove_cmd(self, ctx, resource_id: int):
        await self._reply(ctx, await self.remove_resource(
            ctx.guild, ctx.author, resource_id))


async def setup(bot: "ClubHubBot") -> None:
    await bot.add_cog(OperationsCog(bot))
