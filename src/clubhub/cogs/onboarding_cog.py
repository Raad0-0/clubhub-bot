"""Onboarding Cog (Phase 2): welcome & interests.

Joining the server = general member: the general member role is assigned
automatically, there is NO application/approval. Onboarding is a friendly
interaction — new members pick interests so the committee can see what
members want and plan events toward those interests. Promotion to
Committee stays manual (previous committee picks the newer committee);
Committee members may self-assign team/department roles, never
Admin/HR/Core Committee (hard denylist, even if misconfigured).
"""

from __future__ import annotations

import calendar
import csv
import io
import math
import logging
import re
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Set, Union
from zoneinfo import ZoneInfo

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from clubhub.bot import ClubHubBot

logger = logging.getLogger("clubhub.onboarding")

# Roles that must NEVER be self-assignable, whatever the config says.
HARD_DENYLIST = {
    "admin", "administrator", "hr", "core committee", "committee",
    "club-bot", "clubbot",
}
# Roles that grant private-channel access: denied unless the config
# explicitly lists them in privileged_team_roles_allowed.
PRIVILEGED_TEAM_ROLES = {"support", "support team", "event management"}


def _norm(value: Union[str, int]) -> str:
    return str(value).strip().lower()


def assignable_team_roles(
    configured: Sequence[Union[str, int]],
    privileged_allowed: Sequence[Union[str, int]] = (),
) -> List[Union[str, int]]:
    """Filter configured team roles through the denylists. Hard-denied
    roles are dropped even if configured; privileged roles survive only
    when explicitly allowed."""
    allowed_privileged = {_norm(r) for r in privileged_allowed}
    result: List[Union[str, int]] = []
    for role in configured:
        name = _norm(role)
        if name in HARD_DENYLIST:
            continue
        if name in PRIVILEGED_TEAM_ROLES and name not in allowed_privileged:
            continue
        if role not in result:
            result.append(role)
    return result


def toggle_set(current: Set[str], selected: Sequence[str]) -> Set[str]:
    """Toggle semantics: each selected item flips on/off."""
    result = set(current)
    for item in selected:
        if item in result:
            result.discard(item)
        else:
            result.add(item)
    return result


_BIRTHDAY_RE = re.compile(r"^(\d{1,2})[-/](\d{1,2})$")


def parse_birthday(text: str) -> Optional[tuple[int, int]]:
    """Parse 'MM-DD' (also MM/DD) into (month, day); None if invalid.
    Year is never stored. Feb 29 is accepted (celebrated Feb 28 in
    non-leap years — see is_birthday_due)."""
    match = _BIRTHDAY_RE.match(text.strip())
    if not match:
        return None
    month, day = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        return None
    max_day = 29 if month == 2 else calendar.monthrange(2024, month)[1]
    if not 1 <= day <= max_day:
        return None
    return month, day


def is_birthday_due(month: int, day: int, today: date) -> bool:
    """True if a month/day birthday is celebrated on ``today``.
    Feb 29 birthdays are celebrated on Feb 28 in non-leap years."""
    if (month, day) == (today.month, today.day):
        return True
    if (month, day) == (2, 29) and (today.month, today.day) == (2, 28):
        return not calendar.isleap(today.year)
    return False


def anniversary_years(joined: date, today: date) -> int:
    """Whole years since joining if today is the join anniversary, else 0.
    Feb 29 joins celebrate Feb 28 in non-leap years."""
    if not is_birthday_due(joined.month, joined.day, today):
        return 0
    years = today.year - joined.year
    return years if years >= 1 else 0


def format_interest_analytics(
    interests: Sequence[str],
    counts: Dict[str, int],
    total_profiles: int,
    without_interests: Sequence[Dict[str, Any]],
    recent_joiners: Sequence[Dict[str, Any]],
) -> str:
    """Plain-text interest breakdown for event planning."""
    lines = [f"**Members known to ClubHub:** {total_profiles}"]
    ranked = sorted(interests, key=lambda i: (-counts.get(i, 0), i.lower()))
    lines.append("\n**Interests (plan events toward the top):**")
    for interest in ranked:
        count = counts.get(interest, 0)
        pct = f" ({count * 100 // total_profiles}%)" if total_profiles else ""
        lines.append(f"• {interest}: **{count}**{pct}")
    lines.append(
        f"\n**No interests picked yet:** {len(without_interests)}"
        + (
            " — " + ", ".join(
                str(m.get("user_name") or m["user_id"]) for m in without_interests[:10]
            )
            if without_interests else ""
        )
    )
    if recent_joiners:
        lines.append("\n**Recent joiners:**")
        for member in recent_joiners:
            picked = ", ".join(member.get("interests") or []) or "no interests yet"
            lines.append(
                f"• {member.get('user_name') or member['user_id']} — {picked}"
            )
    return "\n".join(lines)


# -- member directory (compact table, Committee analytics) -------------------

INTEREST_CODES = {
    "app dev": "App", "web dev": "Web", "ai/ml": "AI/ML",
    "design": "Design", "ui/ux": "UI/UX",
    "competitive programming": "CP", "robotics": "Robot",
    "game dev": "Game", "cybersecurity": "Cyber",
    "data science": "Data",
}
ROLE_CODES = {
    "core committee": "Core", "committee": "Comm", "admin": "Admin",
    "administrator": "Admin", "hr": "HR", "support": "Support",
    "event management": "Event", "members": "Member",
    "culture & content": "Culture", "media & communication": "Media",
    "public relations": "PR",
    "student development & innovation unit": "SDIU",
    "photography": "Photo", "graphics": "GFX", "alu devs": "Alu",
}
DIRECTORY_PAGE_SIZE = 25


def _truncate(text: str, width: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[:width - 1].rstrip() + "…"


def directory_row(name: str, roles: Sequence[str],
                  interests: Sequence[str]) -> Dict[str, Any]:
    role_text = ",".join(
        ROLE_CODES.get(_norm(r), _truncate(r, 10))
        for r in roles if _norm(r) != "@everyone") or "Member"
    interest_text = ",".join(
        INTEREST_CODES.get(_norm(i), _truncate(i, 8)) for i in interests) or "-"
    return {"name": name, "roles": list(roles),
            "interests": list(interests),
            "role_text": role_text, "interest_text": interest_text}


def filter_directory(rows: Sequence[Dict[str, Any]],
                     query: str = "") -> List[Dict[str, Any]]:
    """Filter by interest, team/committee role, or name substring.
    'committee' matches Committee/Core; any other query matches interest
    (exact, case-insensitive), role, or name containing it."""
    q = _norm(query)
    ordered = sorted(rows, key=lambda r: _norm(r["name"]))
    if not q:
        return ordered
    result = []
    for row in ordered:
        roles = {_norm(r) for r in row["roles"]}
        interests = {_norm(i) for i in row["interests"]}
        if q == "committee" and roles & {"committee", "core committee"}:
            result.append(row)
        elif q in interests or q in roles or q in _norm(row["name"]):
            result.append(row)
        elif any(q in _norm(i) for i in row["interests"]):
            result.append(row)
    return result


def format_directory_page(rows: Sequence[Dict[str, Any]], page: int = 1,
                          per_page: int = DIRECTORY_PAGE_SIZE,
                          query: str = "") -> Tuple[str, int, int]:
    """(code-block text, page, total_pages); page clamped to bounds."""
    total_pages = max(1, math.ceil(len(rows) / per_page))
    page = min(max(1, int(page or 1)), total_pages)
    chunk = rows[(page - 1) * per_page: page * per_page]
    title = f"👥 Members ({len(rows)})"
    if query:
        title += f" — filter: {query}"
    title += f" · page {page}/{total_pages}"
    lines = [title, "```",
             f"{'Name':<20} {'Roles':<22} Interests",
             f"{'-' * 20} {'-' * 22} {'-' * 24}"]
    for row in chunk:
        lines.append(
            f"{_truncate(row['name'], 20):<20} "
            f"{_truncate(row['role_text'], 22):<22} "
            f"{_truncate(row['interest_text'], 30)}")
    if not chunk:
        lines.append("(no members match)")
    lines.append("```")
    lines.append("Filter: `!members AI/ML` · `!members committee` · "
                 "`!members <name>` · page: `!members 2` · "
                 "export: `!members_csv`")
    return "\n".join(lines), page, total_pages


def directory_csv(rows: Sequence[Dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["name", "roles", "interests"])
    for row in rows:
        writer.writerow([row["name"], "; ".join(row["roles"]),
                         "; ".join(row["interests"])])
    return out.getvalue()


def parse_directory_args(text: str) -> Tuple[str, int]:
    """'AI/ML 2' -> ('AI/ML', 2); '2' -> ('', 2); 'committee' -> (..., 1)."""
    parts = str(text or "").strip().rsplit(None, 1)
    if parts and parts[-1].isdigit():
        query = parts[0] if len(parts) > 1 else ""
        # A bare number is a page only when it is the whole input or the
        # preceding text is a known-style filter; keep simple: last
        # numeric token is always the page.
        return query.strip(), max(1, int(parts[-1]))
    return str(text or "").strip(), 1


class BirthdayModal(ui.Modal, title="Set your birthday 🎂"):
    birthday = ui.TextInput(
        label="Birthday (MM-DD, no year)",
        placeholder="e.g. 12-16",
        required=True,
        max_length=5,
    )
    share = ui.TextInput(
        label="Share it? (yes = announcements + /whois)",
        placeholder="yes / no",
        required=False,
        max_length=3,
    )

    def __init__(self, cog: "OnboardingCog"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction) -> None:
        parsed = parse_birthday(str(self.birthday.value))
        if not parsed:
            await interaction.response.send_message(
                "⚠️ Please use MM-DD format, e.g. `12-16`.", ephemeral=True
            )
            return
        share = str(self.share.value).strip().lower() in ("yes", "y", "true")
        month, day = parsed
        await self.cog.db.set_member_birthday(
            interaction.guild.id, interaction.user.id, month, day, share=share
        )
        note = " We'll celebrate it in the server! 🎉" if share else " Kept private."
        await interaction.response.send_message(
            f"🎂 Birthday saved: **{calendar.month_name[month]} {day}**.{note}",
            ephemeral=True,
        )


class InterestSelect(ui.Select):
    def __init__(self, cog: "OnboardingCog"):
        self.cog = cog
        options = [
            discord.SelectOption(label=name, value=name)
            for name in cog.cfg.interests[:25]
        ]
        super().__init__(
            placeholder="Pick your interests (select again to remove)…",
            min_values=0,
            max_values=max(1, len(options)),
            options=options,
            custom_id="clubhub:onboarding_interests",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_interest_toggle(interaction, list(self.values))


class TeamRoleSelect(ui.Select):
    def __init__(self, cog: "OnboardingCog"):
        self.cog = cog
        roles = assignable_team_roles(
            cog.cfg.team_roles, cog.cfg.privileged_team_roles_allowed
        )
        options = [
            discord.SelectOption(label=str(r), value=str(r)) for r in roles[:25]
        ] or [discord.SelectOption(label="(no team roles configured)", value="")]
        super().__init__(
            placeholder="Committee: toggle your team roles…",
            min_values=0,
            max_values=max(1, len(options)),
            options=options,
            custom_id="clubhub:onboarding_team_roles",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_team_role_toggle(
            interaction, [v for v in self.values if v]
        )


class BirthdayButton(ui.Button):
    def __init__(self, cog: "OnboardingCog"):
        self.cog = cog
        super().__init__(
            label="Set birthday",
            emoji="🎂",
            style=discord.ButtonStyle.secondary,
            custom_id="clubhub:onboarding_birthday",
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BirthdayModal(self.cog))


class InterestPickerView(ui.View):
    """Welcome-message picker: interests + optional birthday."""

    def __init__(self, cog: "OnboardingCog"):
        super().__init__(timeout=None)
        self.add_item(InterestSelect(cog))
        self.add_item(BirthdayButton(cog))


class OnboardingPanelView(ui.View):
    """Public standing panel: interests + birthday only.

    Discord components on a public message are visible to everyone who can
    see the channel — they cannot be hidden per-user — so the Committee
    team-role select deliberately does NOT live here. It has its own
    panel (TeamPanelView) for a Committee-only channel.
    """

    def __init__(self, cog: "OnboardingCog"):
        super().__init__(timeout=None)
        self.add_item(InterestSelect(cog))
        self.add_item(BirthdayButton(cog))


class TeamPanelView(ui.View):
    """Committee team-role panel: team-role toggle select only.

    Post with ``!team_panel`` in a Committee-only channel so general
    members never see the slot. The toggle itself is also gated in
    ``handle_team_role_toggle`` as a second line of defence.
    """

    def __init__(self, cog: "OnboardingCog"):
        super().__init__(timeout=None)
        self.add_item(TeamRoleSelect(cog))


class LegacyOnboardingPanelView(ui.View):
    """Pre-split combined panel (interests + team roles + birthday).

    Registered only so panel messages posted before the split keep
    working after an update: discord.py dispatches persistent components
    by custom_id, and this view re-registers all three legacy custom_ids
    with the same gated callbacks. The old message still *shows* the
    team select to everyone until an admin deletes and re-posts it with
    ``!onboarding_panel`` — visibility is a property of the message, not
    the view — but non-Committee clicks are refused as before.
    """

    def __init__(self, cog: "OnboardingCog"):
        super().__init__(timeout=None)
        self.add_item(InterestSelect(cog))
        self.add_item(TeamRoleSelect(cog))
        self.add_item(BirthdayButton(cog))


class DirectoryView(ui.View):
    """Prev/next pagination for !members (requester-only, gated)."""

    def __init__(self, cog: "OnboardingCog", rows, query: str,
                 page: int, requester_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.rows = list(rows)
        self.query = query
        self.page = page
        self.requester_id = requester_id
        self._sync_buttons()

    def _sync_buttons(self):
        total = max(1, math.ceil(len(self.rows) / DIRECTORY_PAGE_SIZE))
        self.prev_btn.disabled = self.page <= 1
        self.next_btn.disabled = self.page >= total

    async def _turn(self, interaction, delta: int):
        if interaction.user.id != self.requester_id or \
                not self.cog.can_view_analytics(interaction.user):
            await interaction.response.send_message(
                "⛔ Member directory is for Committee/Core/Admin.",
                ephemeral=True)
            return
        text, self.page, _ = format_directory_page(
            self.rows, self.page + delta, query=self.query)
        self._sync_buttons()
        await interaction.response.edit_message(content=text, view=self)

    @ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:members_prev")
    async def prev_btn(self, interaction: discord.Interaction,
                       button: ui.Button):
        await self._turn(interaction, -1)

    @ui.button(label="Next ▶", style=discord.ButtonStyle.secondary,
               custom_id="clubhub:members_next")
    async def next_btn(self, interaction: discord.Interaction,
                       button: ui.Button):
        await self._turn(interaction, 1)


class OnboardingCog(commands.Cog, name="Onboarding"):
    """Welcome & interests: auto general-member role, interest picker and
    analytics, Committee team-role self-assign, /whois, celebrations."""

    def __init__(self, bot: ClubHubBot):
        self.bot = bot
        self.config = bot.config
        self.db = bot.db
        self.cfg = bot.config.onboarding
        self._missing_role_logged: Set[tuple[int, str]] = set()
        if self.cfg.enabled and self.cfg.celebrations_enabled:
            self.celebration_worker.start()

    def cog_unload(self) -> None:
        self.celebration_worker.cancel()

    # -- helpers -----------------------------------------------------------

    def _resolve_role(
        self, guild: discord.Guild, ref: Union[str, int]
    ) -> Optional[discord.Role]:
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            return guild.get_role(int(ref))
        return discord.utils.find(
            lambda r: r.name.lower() == str(ref).lower(), guild.roles
        )

    def _resolve_channel(
        self, guild: discord.Guild, ref: Union[str, int]
    ) -> Optional[discord.TextChannel]:
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            ch = guild.get_channel(int(ref))
            if isinstance(ch, discord.TextChannel):
                return ch
        name = str(ref).lower().lstrip("#")
        return discord.utils.find(
            lambda c: c.name.lower() == name, guild.text_channels
        )

    def _has_role(self, member: Any, refs: Sequence[Union[str, int]]) -> bool:
        wanted = {_norm(r) for r in refs}
        return any(
            _norm(getattr(r, "name", "")) in wanted
            or str(getattr(r, "id", "")) in wanted
            for r in getattr(member, "roles", []) or []
        )

    def is_admin(self, member: Any) -> bool:
        perms = getattr(member, "guild_permissions", None)
        if perms is not None and getattr(perms, "administrator", False):
            return True
        return self._has_role(member, self.config.roles.admin_roles)

    def is_committee(self, member: Any) -> bool:
        return self._has_role(member, [self.cfg.committee_role])

    def can_view_analytics(self, member: Any) -> bool:
        return (
            self.is_admin(member)
            or self.is_committee(member)
            or self._has_role(member, self.cfg.core_roles)
        )

    def can_use_team_roles(self, member: Any) -> bool:
        """Who may toggle team roles / post the team panel:
        Committee, Core Committee, or Admin. (The Admin/HR/Core *roles*
        themselves remain hard-denylisted from self-assign.)"""
        return (
            self.is_admin(member)
            or self.is_committee(member)
            or self._has_role(member, self.cfg.core_roles)
        )

    def _log_missing_role_once(self, guild_id: int, role_ref: Any) -> None:
        key = (guild_id, str(role_ref))
        if key not in self._missing_role_logged:
            self._missing_role_logged.add(key)
            logger.warning(
                "Onboarding role %r not found in guild %s; skipping role "
                "assignment (interest/profile still stored).",
                role_ref, guild_id,
            )

    # -- join flow -----------------------------------------------------------

    async def assign_general_member_role(self, member: discord.Member) -> bool:
        """Everyone who joins is a general member. Missing role or missing
        permission = log, never crash the join flow."""
        role = self._resolve_role(member.guild, self.cfg.general_member_role)
        if role is None:
            self._log_missing_role_once(member.guild.id, self.cfg.general_member_role)
            return False
        if role in getattr(member, "roles", []):
            return True
        try:
            await member.add_roles(role, reason="ClubHub: general member on join")
            return True
        except Exception as e:
            logger.warning(f"Could not assign general member role: {e}")
            return False

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if not self.cfg.enabled or member.bot:
            return
        joined_at = member.joined_at or datetime.now(timezone.utc)
        await self.db.upsert_member_profile(
            member.guild.id, member.id,
            user_name=member.display_name, joined_at=joined_at.isoformat(),
        )
        await self.assign_general_member_role(member)
        await self.send_welcome_with_picker(member)

    async def send_welcome_with_picker(self, member: discord.Member) -> None:
        """Friendly welcome (existing Community greeting) + interest picker.
        Falls back to a simple greeting if welcome is disabled/unavailable."""
        view = InterestPickerView(self)
        community = self.bot.get_cog("Community")
        if community is not None and self.config.welcome.enabled:
            success, _err = await community.send_welcome_greeting(member, view=view)
            if success:
                return
        channel = self._resolve_channel(
            member.guild, self.config.channels.welcome_channel
        )
        if channel is None:
            logger.warning("Welcome channel not resolvable for onboarding greeting.")
            return
        try:
            await channel.send(
                content=member.mention,
                embed=discord.Embed(
                    title=f"Welcome to {self.config.community.name}! 👋",
                    description=(
                        "You're a general member now — no forms, no waiting.\n"
                        "Tell us what you're into below so we can plan events "
                        "you'll actually enjoy. Change them anytime with "
                        "`!interests`."
                    ),
                    color=self.config.community.branding.color,
                ),
                view=view,
            )
        except Exception as e:
            logger.warning(f"Could not send onboarding welcome: {e}")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Backfill profiles for existing members so analytics and
        anniversaries cover the whole server, not just new joiners."""
        if not self.cfg.enabled:
            return
        for guild in self.bot.guilds:
            await self.backfill_guild(guild)

    async def backfill_guild(self, guild: discord.Guild) -> int:
        count = 0
        for member in getattr(guild, "members", []) or []:
            if getattr(member, "bot", False):
                continue
            joined_at = getattr(member, "joined_at", None)
            await self.db.upsert_member_profile(
                guild.id, member.id,
                user_name=getattr(member, "display_name", ""),
                joined_at=joined_at.isoformat() if joined_at else None,
            )
            count += 1
        return count

    # -- interests -----------------------------------------------------------

    async def sync_interest_roles(
        self, member: discord.Member, interests: Set[str]
    ) -> None:
        """Assign/remove configured interest roles that exist in the guild.
        Missing roles are skipped (interest stays stored in SQLite)."""
        for interest, role_ref in self.cfg.interest_roles.items():
            role = self._resolve_role(member.guild, role_ref)
            if role is None:
                if interest in interests:
                    self._log_missing_role_once(member.guild.id, role_ref)
                continue
            has = role in getattr(member, "roles", [])
            try:
                if interest in interests and not has:
                    await member.add_roles(role, reason="ClubHub interest")
                elif interest not in interests and has:
                    await member.remove_roles(role, reason="ClubHub interest removed")
            except Exception as e:
                logger.warning(f"Interest role sync failed for {interest}: {e}")

    async def apply_interest_toggle(
        self, member: discord.Member, selected: Sequence[str]
    ) -> List[str]:
        """Toggle selected interests, persist, sync roles. Returns new set."""
        valid = [s for s in selected if s in self.cfg.interests]
        current = set(await self.db.get_member_interests(member.guild.id, member.id))
        updated = toggle_set(current, valid)
        await self.db.upsert_member_profile(
            member.guild.id, member.id, user_name=member.display_name
        )
        stored = await self.db.set_member_interests(
            member.guild.id, member.id, sorted(updated)
        )
        await self.sync_interest_roles(member, set(stored))
        return stored

    async def handle_interest_toggle(
        self, interaction: discord.Interaction, selected: List[str]
    ) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True
            )
            return
        stored = await self.apply_interest_toggle(interaction.user, selected)
        summary = ", ".join(stored) if stored else "none yet"
        await interaction.response.send_message(
            f"✨ Your interests: **{summary}**\n"
            "We'll plan events toward what members pick. "
            "Select again anytime to add/remove.",
            ephemeral=True,
        )

    # -- team role self-assign (Committee only) ------------------------------

    async def apply_team_role_toggle(
        self, member: discord.Member, selected: Sequence[str]
    ) -> tuple[List[str], List[str]]:
        """Toggle team roles. Returns (now_held, denied). Denied covers
        non-Committee members and any denylisted/non-configured role."""
        if not self.can_use_team_roles(member):
            return [], list(selected)
        allowed = {
            _norm(r): r
            for r in assignable_team_roles(
                self.cfg.team_roles, self.cfg.privileged_team_roles_allowed
            )
        }
        denied: List[str] = []
        for name in selected:
            ref = allowed.get(_norm(name))
            if ref is None:
                denied.append(name)
                continue
            role = self._resolve_role(member.guild, ref)
            if role is None:
                self._log_missing_role_once(member.guild.id, ref)
                denied.append(name)
                continue
            try:
                if role in member.roles:
                    await member.remove_roles(role, reason="ClubHub team self-assign")
                else:
                    await member.add_roles(role, reason="ClubHub team self-assign")
            except Exception as e:
                logger.warning(f"Team role toggle failed for {name}: {e}")
                denied.append(name)
        held = [
            str(r) for r in assignable_team_roles(
                self.cfg.team_roles, self.cfg.privileged_team_roles_allowed
            )
            if self._has_role(member, [r])
        ]
        return held, denied

    async def handle_team_role_toggle(
        self, interaction: discord.Interaction, selected: List[str]
    ) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True
            )
            return
        if not self.can_use_team_roles(interaction.user):
            await interaction.response.send_message(
                "⛔ Team roles are for Committee members. "
                "General members can pick interests instead!",
                ephemeral=True,
            )
            return
        held, denied = await self.apply_team_role_toggle(interaction.user, selected)
        msg = f"🧩 Your team roles: **{', '.join(held) if held else 'none'}**"
        if denied:
            msg += f"\n⚠️ Couldn't toggle: {', '.join(denied)}"
        await interaction.response.send_message(msg, ephemeral=True)

    # -- whois -----------------------------------------------------------------

    async def build_whois_embed(self, member: discord.Member) -> discord.Embed:
        profile = await self.db.get_member_profile(member.guild.id, member.id)
        interests = await self.db.get_member_interests(member.guild.id, member.id)
        embed = discord.Embed(
            title=f"👤 {member.display_name}",
            color=self.config.community.branding.color,
        )
        if getattr(member, "display_avatar", None):
            embed.set_thumbnail(url=member.display_avatar.url)
        role_names = [
            r.name for r in getattr(member, "roles", [])
            if getattr(r, "name", "") not in ("@everyone",)
        ]
        embed.add_field(
            name="Roles", value=", ".join(role_names) or "General member",
            inline=False,
        )
        embed.add_field(
            name="Interests",
            value=", ".join(interests) or "Not picked yet (`!interests`)",
            inline=False,
        )
        joined = getattr(member, "joined_at", None)
        if joined:
            embed.add_field(
                name="Joined server",
                value=joined.strftime("%d %b %Y"),
                inline=True,
            )
        if profile and profile.get("birthday_share") and profile.get("birthday_month"):
            embed.add_field(
                name="Birthday 🎂",
                value=f"{calendar.month_name[profile['birthday_month']]} "
                      f"{profile['birthday_day']}",
                inline=True,
            )
        return embed

    # -- member directory ----------------------------------------------------

    async def directory_rows(self, guild) -> List[Dict[str, Any]]:
        interests_map = await self.db.get_all_member_interests(guild.id)
        rows = []
        for member in getattr(guild, "members", []) or []:
            if getattr(member, "bot", False):
                continue
            roles = [r.name for r in getattr(member, "roles", []) or []
                     if getattr(r, "name", "") not in ("@everyone", "")]
            rows.append(directory_row(
                getattr(member, "display_name", str(member.id)),
                roles, interests_map.get(member.id, [])))
        return sorted(rows, key=lambda r: _norm(r["name"]))

    async def members_text(self, member, guild, query: str = "",
                           page: int = 1):
        """(ok, text, rows, page) — Committee/Core/Admin gated."""
        if not self.can_view_analytics(member):
            return False, ("⛔ Member directory is for "
                           "Committee/Core/Admin."), [], 1
        rows = filter_directory(await self.directory_rows(guild), query)
        text, page, _total = format_directory_page(rows, page, query=query)
        return True, text, rows, page

    # -- celebrations ------------------------------------------------------------

    def _today_local(self) -> date:
        try:
            tz = ZoneInfo(self.cfg.timezone)
        except Exception:
            tz = timezone.utc  # type: ignore[assignment]
        return datetime.now(tz).date()

    async def run_celebrations(
        self, guild: discord.Guild, today: Optional[date] = None
    ) -> List[str]:
        """Announce due birthdays/anniversaries once per year. Returns the
        announcement texts sent (also used by tests)."""
        today = today or self._today_local()
        channel = self._resolve_channel(guild, self.cfg.celebration_channel)
        sent: List[str] = []

        async def announce(user_id: int, kind: str, text: str) -> None:
            if channel is None:
                return
            if not await self.db.claim_celebration(guild.id, user_id, kind, today.year):
                return
            try:
                await channel.send(text)
                sent.append(text)
            except Exception as e:
                logger.warning(f"Celebration announce failed: {e}")

        # Birthdays: shared/opt-in only; query today + Feb 29 on Feb 28.
        birthday_rows = await self.db.get_birthdays_on(guild.id, today.month, today.day)
        if (today.month, today.day) == (2, 28) and not calendar.isleap(today.year):
            birthday_rows += await self.db.get_birthdays_on(guild.id, 2, 29)
        for row in birthday_rows:
            await announce(
                row["user_id"], "birthday",
                f"🎂 Happy birthday <@{row['user_id']}>! "
                f"Have a great day from {self.config.community.name} 🎉",
            )

        for row in await self.db.get_profiles_with_joined_at(guild.id):
            try:
                joined = datetime.fromisoformat(row["joined_at"]).date()
            except (ValueError, TypeError):
                continue
            years = anniversary_years(joined, today)
            if years:
                await announce(
                    row["user_id"], "anniversary",
                    f"🎉 <@{row['user_id']}> has been with "
                    f"{self.config.community.name} for **{years} "
                    f"year{'s' if years != 1 else ''}** today — thank you!",
                )
        return sent

    @tasks.loop(hours=1)
    async def celebration_worker(self) -> None:
        for guild in self.bot.guilds:
            try:
                await self.run_celebrations(guild)
            except Exception as e:
                logger.warning(f"Celebration check failed for {guild.id}: {e}")

    @celebration_worker.before_loop
    async def before_celebration_worker(self) -> None:
        await self.bot.wait_until_ready()

    # -- commands ----------------------------------------------------------------

    @commands.command(name="interests")
    async def interests_cmd(self, ctx: commands.Context) -> None:
        """Pick/update your interests."""
        if not ctx.guild:
            await ctx.send("Use this inside the server.")
            return
        current = await self.db.get_member_interests(ctx.guild.id, ctx.author.id)
        await ctx.send(
            "✨ **Your interests:** "
            + (", ".join(current) if current else "none yet")
            + "\nSelect below to add/remove:",
            view=InterestPickerView(self),
        )

    @app_commands.command(name="interests", description="Pick or update your interests")
    async def interests_slash(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True
            )
            return
        current = await self.db.get_member_interests(
            interaction.guild.id, interaction.user.id
        )
        await interaction.response.send_message(
            "✨ **Your interests:** "
            + (", ".join(current) if current else "none yet")
            + "\nSelect below to add/remove:",
            view=InterestPickerView(self),
            ephemeral=True,
        )

    @commands.command(name="team_roles")
    async def team_roles_cmd(self, ctx: commands.Context) -> None:
        """Committee: toggle your team/department roles."""
        if not ctx.guild or not self.can_use_team_roles(ctx.author):
            await ctx.send("⛔ Team roles are for Committee members.")
            return
        await ctx.send(
            "🧩 Select team roles to add/remove:",
            view=TeamPanelView(self),
        )

    @app_commands.command(
        name="team_roles", description="Committee: toggle your team roles"
    )
    async def team_roles_slash(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member) \
                or not self.can_use_team_roles(interaction.user):
            await interaction.response.send_message(
                "⛔ Team roles are for Committee members.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "🧩 Select team roles to add/remove:",
            view=TeamPanelView(self),
            ephemeral=True,
        )

    @commands.command(name="onboarding_panel")
    async def onboarding_panel_cmd(self, ctx: commands.Context) -> None:
        """Admin: post the public interests panel here (everyone-safe:
        interests + birthday only, no Committee slot)."""
        if not ctx.guild or not self.is_admin(ctx.author):
            await ctx.send("⛔ Only Administrators may post the onboarding panel.")
            return
        await ctx.send(
            embed=discord.Embed(
                title="✨ Pick Your Interests",
                description=(
                    "Tell us what you're into so we can plan events "
                    "toward them. Select again anytime to add/remove.\n"
                    "Optional: set your birthday for a shoutout 🎂"
                ),
                color=self.config.community.branding.color,
            ),
            view=OnboardingPanelView(self),
        )

    @commands.command(name="team_panel")
    async def team_panel_cmd(self, ctx: commands.Context) -> None:
        """Committee/Core/Admin: post the team-role panel here. Post it
        in a Committee-only channel — Discord cannot hide a message's
        components from members who can see the channel."""
        if not ctx.guild or not self.can_use_team_roles(ctx.author):
            await ctx.send(
                "⛔ Only Committee/Core/Admin may post the team panel."
            )
            return
        await ctx.send(
            embed=discord.Embed(
                title="🧩 Committee Team Roles",
                description=(
                    "Committee: toggle your team/department roles below — "
                    "select a role to add it, select it again to remove it.\n"
                    "Admin, HR and Core Committee are never self-assignable."
                ),
                color=self.config.community.branding.color,
            ),
            view=TeamPanelView(self),
        )

    @commands.command(name="interest_stats")
    async def interest_stats_cmd(self, ctx: commands.Context) -> None:
        """Committee: interest breakdown for event planning."""
        if not ctx.guild or not self.can_view_analytics(ctx.author):
            await ctx.send("⛔ Interest analytics are for Committee/Admin.")
            return
        await ctx.send(embed=await self._analytics_embed(ctx.guild.id))

    @app_commands.command(
        name="interest_stats",
        description="Committee: interest breakdown for event planning",
    )
    async def interest_stats_slash(self, interaction: discord.Interaction) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member) \
                or not self.can_view_analytics(interaction.user):
            await interaction.response.send_message(
                "⛔ Interest analytics are for Committee/Admin.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=await self._analytics_embed(interaction.guild.id), ephemeral=True
        )

    async def _analytics_embed(self, guild_id: int) -> discord.Embed:
        counts = await self.db.get_interest_counts(guild_id)
        total = await self.db.count_member_profiles(guild_id)
        without = await self.db.get_members_without_interests(guild_id, limit=1000)
        recent = await self.db.get_recent_joiners(guild_id, limit=10)
        return discord.Embed(
            title="📊 Member interests — event planning",
            description=format_interest_analytics(
                self.cfg.interests, counts, total, without, recent
            ),
            color=self.config.community.branding.color,
        )

    @commands.command(name="whois")
    async def whois_cmd(
        self, ctx: commands.Context,
        member: Optional[discord.Member] = None,
    ) -> None:
        """Show a member's roles, interests, join date, shared birthday."""
        target = member or (ctx.author if isinstance(ctx.author, discord.Member) else None)
        if not ctx.guild or target is None:
            await ctx.send("Use this inside the server.")
            return
        await ctx.send(embed=await self.build_whois_embed(target))

    @app_commands.command(name="whois", description="Show a member's club profile")
    @app_commands.describe(member="Member to look up (defaults to you)")
    async def whois_slash(
        self, interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
    ) -> None:
        target = member or (
            interaction.user if isinstance(interaction.user, discord.Member) else None
        )
        if not interaction.guild or target is None:
            await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            embed=await self.build_whois_embed(target), ephemeral=True
        )

    @commands.command(name="members", aliases=["directory"])
    async def members_cmd(self, ctx: commands.Context, *, text: str = ""):
        """Compact member table (Committee): !members [filter] [page]
        e.g. !members AI/ML · !members committee · !members raad · !members 2"""
        if not ctx.guild:
            await ctx.send("Use this inside the server.")
            return
        query, page = parse_directory_args(text)
        ok, message, rows, page = await self.members_text(
            ctx.author, ctx.guild, query, page)
        if not ok:
            await ctx.send(message)
            return
        view = DirectoryView(self, rows, query, page, ctx.author.id)
        await ctx.send(message, view=view)

    @commands.command(name="members_csv")
    async def members_csv_cmd(self, ctx: commands.Context, *, text: str = ""):
        """Export member directory CSV (Committee): !members_csv [filter]"""
        if not ctx.guild:
            await ctx.send("Use this inside the server.")
            return
        if not self.can_view_analytics(ctx.author):
            await ctx.send("⛔ Member directory is for Committee/Core/Admin.")
            return
        query, _page = parse_directory_args(text)
        rows = filter_directory(await self.directory_rows(ctx.guild), query)
        await ctx.send(
            f"👥 Member directory ({len(rows)} members"
            + (f", filter: {query}" if query else "") + ")",
            file=discord.File(
                io.BytesIO(directory_csv(rows).encode("utf-8")),
                filename="clubhub-members.csv"))

    @commands.command(name="birthday")
    async def birthday_cmd(self, ctx: commands.Context, value: str = "") -> None:
        """Set your birthday: !birthday MM-DD [share] | !birthday off"""
        if not ctx.guild:
            await ctx.send("Use this inside the server.")
            return
        parts = value.strip().split()
        if not parts:
            await ctx.send("Usage: `!birthday MM-DD share` or `!birthday off`")
            return
        if parts[0].lower() == "off":
            await self.db.set_member_birthday(ctx.guild.id, ctx.author.id, None, None)
            await ctx.send("🎂 Birthday removed.")
            return
        parsed = parse_birthday(parts[0])
        if not parsed:
            await ctx.send("⚠️ Use MM-DD format, e.g. `!birthday 12-16 share`.")
            return
        share = len(parts) > 1 and parts[1].lower() in ("share", "yes", "public")
        month, day = parsed
        await self.db.set_member_birthday(
            ctx.guild.id, ctx.author.id, month, day, share=share
        )
        await ctx.send(
            f"🎂 Birthday saved: **{calendar.month_name[month]} {day}**"
            + (" — we'll celebrate it here! 🎉" if share else " (private).")
        )

    @app_commands.command(name="birthday", description="Set your birthday (MM-DD)")
    @app_commands.describe(
        date_mm_dd="Birthday as MM-DD (no year)",
        share="Announce it in the server and show in /whois",
    )
    async def birthday_slash(
        self, interaction: discord.Interaction,
        date_mm_dd: str, share: bool = False,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "Use this inside the server.", ephemeral=True
            )
            return
        if date_mm_dd.strip().lower() == "off":
            await self.db.set_member_birthday(
                interaction.guild.id, interaction.user.id, None, None
            )
            await interaction.response.send_message("🎂 Birthday removed.", ephemeral=True)
            return
        parsed = parse_birthday(date_mm_dd)
        if not parsed:
            await interaction.response.send_message(
                "⚠️ Use MM-DD format, e.g. `12-16`.", ephemeral=True
            )
            return
        month, day = parsed
        await self.db.set_member_birthday(
            interaction.guild.id, interaction.user.id, month, day, share=share
        )
        await interaction.response.send_message(
            f"🎂 Birthday saved: **{calendar.month_name[month]} {day}**"
            + (" — we'll celebrate it here! 🎉" if share else " (private)."),
            ephemeral=True,
        )


async def setup(bot: ClubHubBot) -> None:
    await bot.add_cog(OnboardingCog(bot))
