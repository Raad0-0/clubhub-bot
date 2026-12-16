"""Anti-spam Cog (Phase 1): scam filter, mention spam, raid protection.

Design notes:
- Bots are ignored entirely (including other bots' scam posts): acting on
  bots risks fighting Carl-bot/webhooks, and the MrBeast-style attacks Raad
  reported come from compromised/new *user* accounts.
- A scam phrase alone never deletes: it must come with a non-allowlisted
  link, or the link itself must be a known/lookalike scam domain. That
  keeps normal club chat ("MrBeast video", GitHub/YouTube/event links) safe.
- Every action is logged to the bot-log channel when it resolves, and to
  the Python logger always. Missing channels/roles never raise.
"""

from __future__ import annotations

import logging
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Deque, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from clubhub.bot import ClubHubBot

logger = logging.getLogger("clubhub.antispam")

# ---------------------------------------------------------------------------
# Pure matching logic (unit-tested without Discord)
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\]]+|(?:discord\.gg|discord\.com/invite)/[A-Za-z0-9-]+", re.I)

# Built-in scam phrases. Each must co-occur with a suspicious link (see
# match_scam) unless the domain itself is blocked/lookalike.
DEFAULT_SCAM_PATTERNS: Tuple[str, ...] = (
    r"free\s+(discord\s+)?nitro",
    r"nitro\s+(giveaway|generator|free|claim)",
    r"claim\s+(your\s+)?(free\s+)?nitro",
    r"mr\.?\s?beast.{0,40}(giveaway|giving away|free money|crypto|casino|prize)",
    r"(giveaway|giving away).{0,40}mr\.?\s?beast",
    r"double\s+your\s+(bitcoin|btc|ethereum|eth|crypto)",
    r"send\s+.{0,20}(btc|bitcoin|eth|ethereum).{0,30}(double|2x|back)",
    r"(crypto|bitcoin|btc)\s+(doubling|giveaway|generator)",
    r"free\s+(steam\s+)?gift\s*cards?",
    r"steam\s+(gift|wallet).{0,20}(free|claim|giveaway)",
    r"free\s+robux|robux\s+generator",
    r"you('ve| have)?\s+won\s+.{0,30}(iphone|prize|gift card|\$)",
    r"claim\s+your\s+(prize|reward|gift|bonus)\b",
)

# Domains that are scams by themselves (lookalikes / known scam hosts).
DEFAULT_BLOCKED_DOMAINS: Tuple[str, ...] = (
    "discord-nitro.com", "discordnitro.com", "dlscord.com", "discords.gift",
    "discord.gift", "discordapp.gift", "discord-airdrop.com",
    "steamcommunity.ru", "steancommunity.com", "mrbeast-giveaway.com",
    "free-nitro.com", "nitro-free.com",
)

# Lookalike-domain shapes: discord/steam/mrbeast glued to scam-y TLDs/words.
_LOOKALIKE_RE = re.compile(
    r"(disc[o0]rd|steam|mrbeast|nitro)[a-z0-9-]*\.(gift|click|xyz|top|win|online|site|fun|live|ru)\b"
    r"|(disc[o0]rd|steam)-?(nitro|gift|free|airdrop|giveaway|claim)[a-z0-9-]*\.",
    re.I,
)


def _normalize(text: str) -> str:
    # Drop zero-width chars scammers insert to dodge filters.
    return re.sub(r"[​-‏⁠﻿]", "", text).lower()


def extract_domains(text: str) -> List[str]:
    domains: List[str] = []
    for match in _URL_RE.finditer(text):
        raw = match.group(0)
        if "://" not in raw:
            raw = "https://" + raw
        host = (urlparse(raw).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host:
            domains.append(host)
    return domains


def _domain_matches(domain: str, entries: Sequence[str]) -> bool:
    return any(domain == e.lower() or domain.endswith("." + e.lower()) for e in entries)


def match_scam(
    content: str,
    extra_patterns: Sequence[str] = (),
    blocked_domains: Sequence[str] = (),
    allowed_domains: Sequence[str] = (),
) -> Optional[str]:
    """Return a short reason if the message looks like a scam, else None."""
    if not content:
        return None
    text = _normalize(content)
    domains = extract_domains(content)
    blocked = list(DEFAULT_BLOCKED_DOMAINS) + list(blocked_domains)

    for domain in domains:
        if _domain_matches(domain, allowed_domains):
            continue
        if _domain_matches(domain, blocked) or _LOOKALIKE_RE.search(domain):
            return f"scam domain `{domain}`"

    suspicious_links = [d for d in domains if not _domain_matches(d, allowed_domains)]
    if not suspicious_links:
        return None  # phrase-only or allowlisted links: normal club chat

    for pattern in list(DEFAULT_SCAM_PATTERNS) + list(extra_patterns):
        try:
            if re.search(pattern, text, re.I):
                return f"scam pattern /{pattern}/ with link `{suspicious_links[0]}`"
        except re.error:
            logger.warning("Ignoring invalid anti_spam extra pattern: %r", pattern)
    return None


def count_mentions(message: discord.Message) -> int:
    """Unique user + role mentions; @everyone/@here counts as a mass ping."""
    count = len({u.id for u in getattr(message, "mentions", [])})
    count += len({r.id for r in getattr(message, "role_mentions", [])})
    if getattr(message, "mention_everyone", False):
        count += 10
    return count


def is_new_account(member: discord.Member, new_account_days: int,
                   now: Optional[datetime] = None) -> bool:
    created = getattr(member, "created_at", None)
    if created is None:
        return False
    now = now or datetime.now(timezone.utc)
    return (now - created) < timedelta(days=max(new_account_days, 0))


class RaidDetector:
    """Sliding-window join counter, one instance per guild."""

    def __init__(self, join_limit: int, window_seconds: int):
        self.join_limit = max(join_limit, 2)
        self.window = timedelta(seconds=max(window_seconds, 1))
        self._joins: Deque[datetime] = deque()

    def record_join(self, now: Optional[datetime] = None) -> bool:
        """Record a join; True when the window now holds >= join_limit."""
        now = now or datetime.now(timezone.utc)
        self._joins.append(now)
        cutoff = now - self.window
        while self._joins and self._joins[0] < cutoff:
            self._joins.popleft()
        return len(self._joins) >= self.join_limit

    @property
    def recent_joins(self) -> int:
        return len(self._joins)


def timeout_for_offense(offense_count: int, timeout_minutes: Sequence[int]) -> Optional[int]:
    """Offense 1 = delete only; 2+ = timeout from the list (last repeats)."""
    if offense_count < 2 or not timeout_minutes:
        return None
    idx = min(offense_count - 2, len(timeout_minutes) - 1)
    return int(timeout_minutes[idx])


def _has_any_role(member: discord.Member, role_refs: Sequence[Union[str, int]]) -> bool:
    names = {str(r).lower() for r in role_refs}
    ids = {r for r in role_refs if isinstance(r, int)}
    return any(
        getattr(role, "name", "").lower() in names or getattr(role, "id", None) in ids
        for role in getattr(member, "roles", []) or []
    )


# ---------------------------------------------------------------------------
# Persistent ban button
# ---------------------------------------------------------------------------

class AntiSpamBanView(ui.View):
    """Ban button on bot-log alerts. Static custom_id + DB lookup of the
    alert message, so it keeps working after a bot restart."""

    def __init__(self, cog: "AntiSpamCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @ui.button(label="Ban offender", style=discord.ButtonStyle.danger,
               emoji="🔨", custom_id="clubhub:antispam_ban")
    async def ban_button(self, interaction: discord.Interaction, button: ui.Button) -> None:
        await self.cog.handle_ban_button(interaction)


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------

class AntiSpamCog(commands.Cog, name="AntiSpam"):
    """Scam/mention-spam filter, raid protection, repeat-offender escalation."""

    def __init__(self, bot: "ClubHubBot"):
        self.bot = bot
        self.config = bot.config
        self.db = bot.db
        self.cfg = bot.config.anti_spam
        self._raid_detectors: Dict[int, RaidDetector] = {}
        # guild_id -> {"expires": datetime, "slowmodes": {channel_id: previous}}
        self._raid_state: Dict[int, Dict] = {}
        self.raid_expiry_worker.start()

    def cog_unload(self) -> None:
        self.raid_expiry_worker.cancel()

    # -- permission helpers -------------------------------------------------

    def is_exempt(self, member: Union[discord.User, discord.Member]) -> bool:
        if getattr(member, "bot", False):
            return True
        if not isinstance(member, discord.Member):
            return True  # DMs / non-members are never acted on
        if member.guild_permissions.administrator:
            return True
        return _has_any_role(
            member, list(self.config.roles.admin_roles) + list(self.cfg.exempt_roles)
        )

    def can_moderate(self, member: Union[discord.User, discord.Member]) -> bool:
        """Admin/Core gate for the ban button and admin commands."""
        if not isinstance(member, discord.Member):
            return False
        if member.guild_permissions.administrator:
            return True
        return _has_any_role(
            member, list(self.config.roles.admin_roles) + list(self.cfg.core_roles)
        )

    # -- logging ------------------------------------------------------------

    def _resolve_bot_log(self, guild: discord.Guild) -> Optional[discord.TextChannel]:
        ref = self.config.channels.bot_log_channel
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            ch = guild.get_channel(int(ref))
            if isinstance(ch, discord.TextChannel):
                return ch
        name = str(ref).lower().lstrip("#")
        return discord.utils.find(
            lambda c: c.name.lower() == name, guild.text_channels
        )

    async def _log(self, guild: discord.Guild, title: str, description: str,
                   view: Optional[ui.View] = None) -> Optional[discord.Message]:
        logger.info("AntiSpam [%s] %s — %s", guild.name, title, description)
        channel = self._resolve_bot_log(guild)
        if channel is None:
            return None
        embed = discord.Embed(
            title=f"🛡️ {title}",
            description=description[:4000],
            color=self.config.community.branding.warning_color,
            timestamp=datetime.now(timezone.utc),
        )
        try:
            return await channel.send(embed=embed, view=view)
        except Exception as e:  # missing perms etc.: logger already has it
            logger.warning("Could not post anti-spam log to #%s: %s", channel.name, e)
            return None

    # -- offense handling ----------------------------------------------------

    async def _handle_offense(self, message: discord.Message, kind: str, detail: str) -> None:
        member = message.author
        guild = message.guild
        assert isinstance(member, discord.Member) and guild is not None

        try:
            await message.delete()
        except Exception as e:
            logger.warning("AntiSpam could not delete message %s: %s", message.id, e)

        count = await self.db.record_spam_offense(
            guild.id, member.id, str(member), kind, detail,
            decay_days=self.cfg.offense_decay_days,
        )
        timeout_min = timeout_for_offense(count, self.cfg.timeout_minutes)
        action = "message deleted"
        if timeout_min:
            try:
                await member.timeout(
                    timedelta(minutes=timeout_min),
                    reason=f"ClubHub anti-spam: {kind} (offense #{count})",
                )
                action += f", timed out {timeout_min} min"
            except Exception as e:
                action += f", timeout FAILED ({e})"

        snippet = (message.content or "")[:300]
        desc = (
            f"**Member:** {member.mention} (`{member}`, id {member.id})\n"
            f"**Channel:** {getattr(message.channel, 'mention', message.channel)}\n"
            f"**Kind:** {kind} — {detail}\n"
            f"**Offense:** #{count} in {self.cfg.offense_decay_days}d · **Action:** {action}\n"
            f"**Message:** {snippet!r}"
        )
        if count >= self.cfg.alert_threshold:
            alert = await self._log(
                guild, "Repeat spam offender — ban?",
                desc + "\n\nAdmin/Core: use the button to ban this account.",
                view=AntiSpamBanView(self),
            )
            if alert is not None:
                await self.db.save_spam_ban_alert(alert.id, guild.id, member.id)
        else:
            await self._log(guild, "Spam removed", desc)

        try:
            await member.send(
                f"🛡️ Your message in **{guild.name}** was removed by ClubHub anti-spam "
                f"({kind}). Repeated spam leads to timeouts and a ban. "
                "If this was a mistake, contact a committee member."
            )
        except Exception:
            pass  # DMs closed: fine

    async def handle_ban_button(self, interaction: discord.Interaction) -> None:
        if not self.can_moderate(interaction.user):
            await interaction.response.send_message(
                "⛔ Only Admin / Core Committee can use this button.", ephemeral=True
            )
            return
        if interaction.message is None or interaction.guild is None:
            await interaction.response.send_message("Alert not found.", ephemeral=True)
            return
        alert = await self.db.get_spam_ban_alert(interaction.message.id)
        if not alert or alert["guild_id"] != interaction.guild.id:
            await interaction.response.send_message(
                "This alert is no longer tracked.", ephemeral=True
            )
            return
        if alert["resolved_by_id"]:
            await interaction.response.send_message(
                "Already handled by another moderator.", ephemeral=True
            )
            return
        target_id = int(alert["user_id"])
        try:
            await interaction.guild.ban(
                discord.Object(id=target_id),
                reason=f"ClubHub anti-spam repeat offender (banned by {interaction.user})",
                delete_message_days=1,
            )
        except Exception as e:
            await interaction.response.send_message(
                f"⚠️ Ban failed: {e}", ephemeral=True
            )
            return
        await self.db.resolve_spam_ban_alert(interaction.message.id, interaction.user.id)
        await interaction.response.send_message(
            f"🔨 Banned <@{target_id}> (id {target_id}).", ephemeral=True
        )
        await self._log(
            interaction.guild, "Spam offender banned",
            f"<@{target_id}> (id {target_id}) banned by {interaction.user.mention} "
            "via anti-spam alert button.",
        )

    # -- message filter -------------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self.cfg.enabled or message.guild is None:
            return
        if message.author.bot or self.is_exempt(message.author):
            return

        reason = match_scam(
            message.content or "",
            extra_patterns=self.cfg.extra_scam_patterns,
            blocked_domains=self.cfg.blocked_domains,
            allowed_domains=self.cfg.allowed_domains,
        )
        if reason:
            await self._handle_offense(message, "scam", reason)
            return

        mentions = count_mentions(message)
        limit = self.cfg.mention_limit
        if isinstance(message.author, discord.Member) and is_new_account(
            message.author, self.cfg.new_account_days
        ):
            limit = min(limit, self.cfg.new_account_mention_limit)
        if mentions > limit:
            await self._handle_offense(
                message, "mention_spam", f"{mentions} mentions (limit {limit})"
            )

    # -- raid protection -------------------------------------------------------

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if not self.cfg.enabled or member.bot:
            return
        detector = self._raid_detectors.setdefault(
            member.guild.id,
            RaidDetector(self.cfg.raid_join_limit, self.cfg.raid_window_seconds),
        )
        if detector.record_join() and member.guild.id not in self._raid_state:
            await self._activate_raid_mode(
                member.guild,
                f"{detector.recent_joins} joins in {self.cfg.raid_window_seconds}s",
            )

    async def _activate_raid_mode(self, guild: discord.Guild, reason: str) -> bool:
        if guild.id in self._raid_state:
            return False
        previous: Dict[int, int] = {}
        for channel in guild.text_channels:
            try:
                everyone = guild.default_role
                perms = channel.permissions_for(everyone)
                if not (perms.view_channel and perms.send_messages):
                    continue  # private/staff channels untouched
                if channel.slowmode_delay < self.cfg.raid_slowmode_seconds:
                    previous[channel.id] = channel.slowmode_delay
                    await channel.edit(
                        slowmode_delay=self.cfg.raid_slowmode_seconds,
                        reason="ClubHub raid protection",
                    )
            except Exception as e:
                logger.warning("Raid slowmode failed on #%s: %s", channel.name, e)
        self._raid_state[guild.id] = {
            "expires": datetime.now(timezone.utc)
            + timedelta(minutes=self.cfg.raid_duration_minutes),
            "slowmodes": previous,
        }
        await self._log(
            guild, "Raid mode ON",
            f"Trigger: {reason}. Slowmode {self.cfg.raid_slowmode_seconds}s on "
            f"{len(previous)} public channel(s) for {self.cfg.raid_duration_minutes} min. "
            "Admin/Core can end early with `!antispam raid off`.",
        )
        return True

    async def _deactivate_raid_mode(self, guild: discord.Guild, reason: str) -> bool:
        state = self._raid_state.pop(guild.id, None)
        if state is None:
            return False
        for channel_id, previous in state["slowmodes"].items():
            channel = guild.get_channel(channel_id)
            if isinstance(channel, discord.TextChannel):
                try:
                    # Only restore if nobody changed it meanwhile.
                    if channel.slowmode_delay == self.cfg.raid_slowmode_seconds:
                        await channel.edit(
                            slowmode_delay=previous,
                            reason="ClubHub raid protection ended",
                        )
                except Exception as e:
                    logger.warning("Raid slowmode restore failed on #%s: %s",
                                   channel.name, e)
        await self._log(guild, "Raid mode OFF", f"Reason: {reason}. Slowmodes restored.")
        return True

    @tasks.loop(seconds=30)
    async def raid_expiry_worker(self) -> None:
        now = datetime.now(timezone.utc)
        for guild_id, state in list(self._raid_state.items()):
            if now >= state["expires"]:
                guild = self.bot.get_guild(guild_id)
                if guild is not None:
                    await self._deactivate_raid_mode(guild, "timer expired")
                else:
                    self._raid_state.pop(guild_id, None)

    @raid_expiry_worker.before_loop
    async def before_raid_expiry_worker(self) -> None:
        await self.bot.wait_until_ready()

    # -- admin commands ---------------------------------------------------------

    def _status_text(self, guild: discord.Guild) -> str:
        state = self._raid_state.get(guild.id)
        raid = (
            f"ON until <t:{int(state['expires'].timestamp())}:R>"
            if state else "off"
        )
        return (
            f"🛡️ Anti-spam: **{'enabled' if self.cfg.enabled else 'DISABLED'}** · "
            f"raid mode: **{raid}**\n"
            f"Mention limit {self.cfg.mention_limit} "
            f"(new accounts <{self.cfg.new_account_days}d: {self.cfg.new_account_mention_limit}) · "
            f"raid trigger {self.cfg.raid_join_limit} joins/{self.cfg.raid_window_seconds}s · "
            f"timeouts {self.cfg.timeout_minutes} min · ban alert at offense "
            f"#{self.cfg.alert_threshold} · decay {self.cfg.offense_decay_days}d"
        )

    async def _offenses_text(self, guild: discord.Guild,
                             member: Optional[discord.Member]) -> str:
        rows = await self.db.get_recent_spam_offenses(
            guild.id, member.id if member else None, limit=10
        )
        if not rows:
            return "No spam offenses recorded" + (f" for {member.mention}." if member else ".")
        lines = [
            f"• <@{r['user_id']}> — {r['kind']} ({r['detail']}) at {r['created_at'][:16]}Z"
            for r in rows
        ]
        return "**Recent spam offenses:**\n" + "\n".join(lines)

    @commands.group(name="antispam", invoke_without_command=True)
    async def antispam_group(self, ctx: commands.Context) -> None:
        """Anti-spam admin tools (Admin/Core)."""
        if not self.can_moderate(ctx.author):
            await ctx.send("⛔ Admin / Core Committee only.")
            return
        await ctx.send(
            self._status_text(ctx.guild)
            + "\n`!antispam raid on|off` · `!antispam offenses [@member]` · "
              "`!antispam clear @member`"
        )

    @antispam_group.command(name="raid")
    async def antispam_raid(self, ctx: commands.Context, mode: str) -> None:
        if not self.can_moderate(ctx.author):
            await ctx.send("⛔ Admin / Core Committee only.")
            return
        mode = mode.lower()
        if mode == "on":
            done = await self._activate_raid_mode(ctx.guild, f"manual by {ctx.author}")
            await ctx.send("🛡️ Raid mode ON." if done else "Raid mode already on.")
        elif mode == "off":
            done = await self._deactivate_raid_mode(ctx.guild, f"manual by {ctx.author}")
            await ctx.send("Raid mode OFF." if done else "Raid mode was not on.")
        else:
            await ctx.send("Usage: `!antispam raid on|off`")

    @antispam_group.command(name="offenses")
    async def antispam_offenses(
        self, ctx: commands.Context, member: Optional[discord.Member] = None
    ) -> None:
        if not self.can_moderate(ctx.author):
            await ctx.send("⛔ Admin / Core Committee only.")
            return
        await ctx.send(await self._offenses_text(ctx.guild, member))

    @antispam_group.command(name="clear")
    async def antispam_clear(self, ctx: commands.Context, member: discord.Member) -> None:
        if not self.can_moderate(ctx.author):
            await ctx.send("⛔ Admin / Core Committee only.")
            return
        removed = await self.db.clear_spam_offenses(ctx.guild.id, member.id)
        await ctx.send(f"Cleared {removed} offense(s) for {member.mention}.")

    @app_commands.command(name="antispam_status",
                          description="Show anti-spam / raid-mode status (Admin/Core)")
    async def antispam_status_slash(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not self.can_moderate(interaction.user):
            await interaction.response.send_message(
                "⛔ Admin / Core Committee only.", ephemeral=True)
            return
        await interaction.response.send_message(
            self._status_text(interaction.guild), ephemeral=True)

    @app_commands.command(name="antispam_raid",
                          description="Turn raid mode on/off (Admin/Core)")
    @app_commands.describe(mode="on or off")
    async def antispam_raid_slash(self, interaction: discord.Interaction, mode: str) -> None:
        if interaction.guild is None or not self.can_moderate(interaction.user):
            await interaction.response.send_message(
                "⛔ Admin / Core Committee only.", ephemeral=True)
            return
        mode = mode.lower()
        if mode == "on":
            done = await self._activate_raid_mode(
                interaction.guild, f"manual by {interaction.user}")
            text = "🛡️ Raid mode ON." if done else "Raid mode already on."
        elif mode == "off":
            done = await self._deactivate_raid_mode(
                interaction.guild, f"manual by {interaction.user}")
            text = "Raid mode OFF." if done else "Raid mode was not on."
        else:
            text = "Usage: mode must be `on` or `off`."
        await interaction.response.send_message(text, ephemeral=True)

    @app_commands.command(name="antispam_offenses",
                          description="Recent spam offenses (Admin/Core)")
    @app_commands.describe(member="Optional member to filter by")
    async def antispam_offenses_slash(
        self, interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
    ) -> None:
        if interaction.guild is None or not self.can_moderate(interaction.user):
            await interaction.response.send_message(
                "⛔ Admin / Core Committee only.", ephemeral=True)
            return
        await interaction.response.send_message(
            await self._offenses_text(interaction.guild, member), ephemeral=True)


async def setup(bot: "ClubHubBot") -> None:
    await bot.add_cog(AntiSpamCog(bot))
