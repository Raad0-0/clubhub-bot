"""Unit tests for Phase 2 onboarding (fakes only; no live Discord)."""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from clubhub.cogs.onboarding_cog import (
    LegacyOnboardingPanelView,
    OnboardingCog,
    OnboardingPanelView,
    TeamPanelView,
    anniversary_years,
    assignable_team_roles,
    format_interest_analytics,
    is_birthday_due,
    parse_birthday,
    toggle_set,
)
from clubhub.config import AppConfig, load_config
from clubhub.database import DatabaseManager


# -- fakes --------------------------------------------------------------------

class FakeRole:
    def __init__(self, name, role_id):
        self.name = name
        self.id = role_id


class FakeMember:
    def __init__(self, guild, user_id=42, name="New Member", role_names=()):
        self.guild = guild
        self.id = user_id
        self.display_name = name
        self.bot = False
        self.display_avatar = None
        self.joined_at = datetime(2026, 12, 16, tzinfo=timezone.utc)
        self.guild_permissions = SimpleNamespace(administrator=False)
        self.roles = [guild.role(n) for n in role_names]
        self.mention = f"<@{user_id}>"

    async def add_roles(self, role, reason=None):
        if role not in self.roles:
            self.roles.append(role)

    async def remove_roles(self, role, reason=None):
        if role in self.roles:
            self.roles.remove(role)

    def role_names(self):
        return [r.name for r in self.roles]


class FakeGuild:
    def __init__(self, role_names=(), guild_id=777):
        self.id = guild_id
        self.roles = [FakeRole(n, 1000 + i) for i, n in enumerate(role_names)]
        self.members = []
        self.text_channels = []

    def role(self, name):
        for r in self.roles:
            if r.name == name:
                return r
        role = FakeRole(name, 9000 + len(self.roles))
        self.roles.append(role)
        return role

    def get_role(self, role_id):
        return next((r for r in self.roles if r.id == role_id), None)

    def get_channel(self, channel_id):
        return None


async def _cog(tmp_path, config=None):
    db = DatabaseManager(db_path=str(tmp_path / "test.db"))
    await db.connect()
    bot = MagicMock()
    bot.config = config or AppConfig(discord_token="x")
    bot.db = db
    bot.get_cog = MagicMock(return_value=None)
    cog = OnboardingCog.__new__(OnboardingCog)
    cog.bot = bot
    cog.config = bot.config
    cog.db = db
    cog.cfg = bot.config.onboarding
    cog._missing_role_logged = set()
    return cog, db


# -- pure helpers ---------------------------------------------------------------

def test_toggle_set():
    assert toggle_set(set(), ["App Dev"]) == {"App Dev"}
    assert toggle_set({"App Dev"}, ["App Dev", "Design"]) == {"Design"}
    assert toggle_set({"App Dev"}, []) == {"App Dev"}


def test_assignable_team_roles_denylists():
    configured = [
        "Photography", "Admin", "HR", "Core Committee", "Committee",
        "Club-Bot", "Support", "Event Management", "Graphics",
    ]
    # Hard-denied always; Support/Event Management denied by default.
    assert assignable_team_roles(configured) == ["Photography", "Graphics"]
    # Privileged roles only when explicitly allowed; hard denylist stays.
    assert assignable_team_roles(
        configured, privileged_allowed=["Support", "Admin"]
    ) == ["Photography", "Support", "Graphics"]


def test_parse_birthday():
    assert parse_birthday("12-16") == (12, 16)
    assert parse_birthday("2/29") == (2, 29)
    assert parse_birthday("13-01") is None
    assert parse_birthday("04-31") is None
    assert parse_birthday("2026-12-16") is None
    assert parse_birthday("hello") is None


def test_birthday_and_anniversary_due():
    assert is_birthday_due(12, 16, date(2026, 12, 16)) is True
    assert is_birthday_due(12, 16, date(2026, 12, 17)) is False
    # Feb 29 -> Feb 28 in non-leap years only.
    assert is_birthday_due(2, 29, date(2027, 2, 28)) is True
    assert is_birthday_due(2, 29, date(2028, 2, 28)) is False
    assert is_birthday_due(2, 29, date(2028, 2, 29)) is True

    assert anniversary_years(date(2024, 12, 16), date(2026, 12, 16)) == 2
    assert anniversary_years(date(2026, 12, 16), date(2026, 12, 16)) == 0
    assert anniversary_years(date(2024, 12, 16), date(2026, 12, 17)) == 0


def test_format_interest_analytics():
    text = format_interest_analytics(
        ["App Dev", "Design"],
        {"App Dev": 3, "Design": 1},
        total_profiles=4,
        without_interests=[{"user_id": 9, "user_name": "Quiet One"}],
        recent_joiners=[{"user_id": 5, "user_name": "Newbie",
                         "interests": ["App Dev"]}],
    )
    assert "App Dev: **3** (75%)" in text
    assert "No interests picked yet:** 1" in text
    assert "Quiet One" in text
    assert "Newbie — App Dev" in text


def test_onboarding_config_defaults_and_override(tmp_path):
    cfg = load_config(config_path=tmp_path / "nonexistent.yaml")
    assert cfg.onboarding.enabled is True
    assert cfg.onboarding.general_member_role == "Members"
    assert cfg.onboarding.interests[0] == "App Dev"
    assert len(cfg.onboarding.interests) == 10
    assert cfg.onboarding.timezone == "Asia/Dhaka"
    assert "Alu Devs" not in cfg.onboarding.team_roles

    custom = tmp_path / "config.yaml"
    custom.write_text(
        "onboarding:\n  interests: [Chess, Music]\n  celebration_channel: general\n"
    )
    cfg2 = load_config(config_path=custom)
    assert cfg2.onboarding.interests == ["Chess", "Music"]
    assert cfg2.onboarding.interest_roles == {"Chess": "Chess", "Music": "Music"}
    assert cfg2.onboarding.celebration_channel == "general"
    assert cfg2.onboarding.general_member_role == "Members"  # untouched default


# -- join flow --------------------------------------------------------------------

async def test_join_assigns_general_member_role_and_profile(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Members", "Committee"])
    member = FakeMember(guild)
    cog.send_welcome_with_picker = AsyncMock()

    await cog.on_member_join(member)

    assert "Members" in member.role_names()
    profile = await db.get_member_profile(guild.id, member.id)
    assert profile is not None
    assert profile["joined_at"] is not None
    cog.send_welcome_with_picker.assert_awaited_once()
    await db.close()


async def test_join_missing_members_role_does_not_crash(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Committee"])  # no Members role
    member = FakeMember(guild)
    cog.send_welcome_with_picker = AsyncMock()

    await cog.on_member_join(member)  # must not raise

    assert member.role_names() == []
    assert await db.get_member_profile(guild.id, member.id) is not None
    await db.close()


# -- interests ----------------------------------------------------------------------

async def test_interest_toggle_stores_and_syncs_existing_roles(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Members", "App Dev"])  # Design role does NOT exist
    member = FakeMember(guild, role_names=["Members"])

    stored = await cog.apply_interest_toggle(member, ["App Dev", "Design"])
    assert stored == ["App Dev", "Design"]
    assert "App Dev" in member.role_names()       # existing role assigned
    assert "Design" not in member.role_names()    # missing role: stored only
    assert await db.get_member_interests(guild.id, member.id) == stored

    # Toggling App Dev again removes it (and its role); invalid ignored.
    stored = await cog.apply_interest_toggle(member, ["App Dev", "Nonsense"])
    assert stored == ["Design"]
    assert "App Dev" not in member.role_names()
    await db.close()


async def test_interest_analytics_counts(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Members"])
    a = FakeMember(guild, user_id=1, name="A")
    b = FakeMember(guild, user_id=2, name="B")
    c = FakeMember(guild, user_id=3, name="C")
    for m in (a, b, c):
        await db.upsert_member_profile(
            guild.id, m.id, user_name=m.display_name,
            joined_at=m.joined_at.isoformat(),
        )
    await cog.apply_interest_toggle(a, ["App Dev", "AI/ML"])
    await cog.apply_interest_toggle(b, ["App Dev"])

    assert await db.get_interest_counts(guild.id) == {"App Dev": 2, "AI/ML": 1}
    without = await db.get_members_without_interests(guild.id)
    assert [m["user_id"] for m in without] == [3]
    recent = await db.get_recent_joiners(guild.id)
    assert len(recent) == 3
    embed = await cog._analytics_embed(guild.id)
    assert "App Dev: **2**" in embed.description
    await db.close()


def test_analytics_gate(tmp_path):
    import asyncio

    async def run():
        cog, db = await _cog(tmp_path)
        guild = FakeGuild(["Members", "Committee", "Core Committee", "Admin"])
        assert cog.can_view_analytics(FakeMember(guild, role_names=["Members"])) is False
        assert cog.can_view_analytics(FakeMember(guild, role_names=["Committee"])) is True
        assert cog.can_view_analytics(FakeMember(guild, role_names=["Core Committee"])) is True
        assert cog.can_view_analytics(FakeMember(guild, role_names=["Admin"])) is True
        await db.close()

    asyncio.run(run())


# -- team role self-assign -----------------------------------------------------------

async def test_team_role_self_assign_committee_only(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Members", "Committee", "Photography", "Admin", "Support"])
    general = FakeMember(guild, user_id=1, role_names=["Members"])
    committee = FakeMember(guild, user_id=2, role_names=["Members", "Committee"])

    held, denied = await cog.apply_team_role_toggle(general, ["Photography"])
    assert held == [] and denied == ["Photography"]
    assert "Photography" not in general.role_names()

    held, denied = await cog.apply_team_role_toggle(committee, ["Photography"])
    assert held == ["Photography"] and denied == []
    assert "Photography" in committee.role_names()

    # Toggle off again.
    held, _ = await cog.apply_team_role_toggle(committee, ["Photography"])
    assert held == []
    assert "Photography" not in committee.role_names()
    await db.close()


async def test_team_role_denylisted_even_if_configured(tmp_path):
    config = AppConfig(discord_token="x")
    config.onboarding.team_roles = ["Admin", "HR", "Core Committee", "Support",
                                    "Event Management", "Photography"]
    cog, db = await _cog(tmp_path, config=config)
    guild = FakeGuild(["Committee", "Admin", "HR", "Core Committee", "Support",
                       "Event Management", "Photography"])
    committee = FakeMember(guild, role_names=["Committee"])

    held, denied = await cog.apply_team_role_toggle(
        committee, ["Admin", "HR", "Core Committee", "Support",
                    "Event Management", "Photography"]
    )
    assert held == ["Photography"]
    assert set(denied) == {"Admin", "HR", "Core Committee", "Support",
                           "Event Management"}
    assert committee.role_names() == ["Committee", "Photography"]
    await db.close()


# -- whois + celebrations -------------------------------------------------------------

async def test_whois_shows_interests_and_shared_birthday_only(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Members", "Committee"])
    member = FakeMember(guild, role_names=["Members", "Committee"])
    await cog.apply_interest_toggle(member, ["Robotics"])
    await db.set_member_birthday(guild.id, member.id, 12, 16, share=False)

    embed = await cog.build_whois_embed(member)
    fields = {f.name: f.value for f in embed.fields}
    assert "Robotics" in fields["Interests"]
    assert "Committee" in fields["Roles"]
    assert "Birthday 🎂" not in fields  # private birthday stays hidden

    await db.set_member_birthday(guild.id, member.id, 12, 16, share=True)
    embed = await cog.build_whois_embed(member)
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Birthday 🎂"] == "December 16"
    await db.close()


async def test_celebrations_announce_once_and_opt_in_only(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Members"])
    channel = SimpleNamespace(
        name="announcements", id=555, send=AsyncMock()
    )
    guild.text_channels = [channel]
    # _resolve_channel uses discord.utils.find over text_channels + isinstance
    # check only for ID refs; name lookup works with the fake.
    cog._resolve_channel = lambda g, ref: channel

    await db.upsert_member_profile(
        guild.id, 1, user_name="Shared",
        joined_at=datetime(2024, 12, 16, tzinfo=timezone.utc).isoformat(),
    )
    await db.set_member_birthday(guild.id, 1, 12, 16, share=True)
    await db.upsert_member_profile(
        guild.id, 2, user_name="Private",
        joined_at=datetime(2026, 6, 1, tzinfo=timezone.utc).isoformat(),
    )
    await db.set_member_birthday(guild.id, 2, 12, 16, share=False)

    sent = await cog.run_celebrations(guild, today=date(2026, 12, 16))
    assert len(sent) == 2  # birthday + 2-year anniversary, member 1 only
    assert all("<@1>" in text for text in sent)

    # Second run same day: claimed already, nothing re-posted.
    assert await cog.run_celebrations(guild, today=date(2026, 12, 16)) == []
    await db.close()


# -- panel split (public interests vs Committee team roles) --------------------

def _custom_ids(view):
    return [getattr(item, "custom_id", None) for item in view.children]


async def test_public_panel_has_no_team_select(tmp_path):
    cog, db = await _cog(tmp_path)
    public_ids = _custom_ids(OnboardingPanelView(cog))
    assert public_ids == [
        "clubhub:onboarding_interests",
        "clubhub:onboarding_birthday",
    ]
    assert "clubhub:onboarding_team_roles" not in public_ids
    # Team panel is the team select only; legacy combined view still
    # registers all three custom_ids so pre-split messages keep working.
    assert _custom_ids(TeamPanelView(cog)) == ["clubhub:onboarding_team_roles"]
    assert _custom_ids(LegacyOnboardingPanelView(cog)) == [
        "clubhub:onboarding_interests",
        "clubhub:onboarding_team_roles",
        "clubhub:onboarding_birthday",
    ]
    await db.close()


def _fake_ctx(guild, author):
    return SimpleNamespace(guild=guild, author=author, send=AsyncMock())


async def test_team_panel_command_gated(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(
        ["Members", "Committee", "Core Committee", "Admin", "Photography"]
    )

    # General member: refused, no panel posted.
    general = FakeMember(guild, user_id=1, role_names=["Members"])
    ctx = _fake_ctx(guild, general)
    await cog.team_panel_cmd.callback(cog, ctx)
    ctx.send.assert_awaited_once()
    assert "⛔" in ctx.send.await_args.args[0]
    assert "view" not in ctx.send.await_args.kwargs

    # Committee, Core, and Admin may post it; view is team-select only.
    for user_id, roles in [
        (2, ["Committee"]), (3, ["Core Committee"]), (4, ["Admin"]),
    ]:
        ctx = _fake_ctx(guild, FakeMember(guild, user_id=user_id, role_names=roles))
        await cog.team_panel_cmd.callback(cog, ctx)
        kwargs = ctx.send.await_args.kwargs
        assert isinstance(kwargs["view"], TeamPanelView)
        assert _custom_ids(kwargs["view"]) == ["clubhub:onboarding_team_roles"]
        assert "Committee" in kwargs["embed"].title
    await db.close()


async def test_onboarding_panel_command_public_text(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Members", "Admin", "Photography"])

    # Non-admin cannot post the standing panel.
    ctx = _fake_ctx(guild, FakeMember(guild, user_id=1, role_names=["Members"]))
    await cog.onboarding_panel_cmd.callback(cog, ctx)
    assert "⛔" in ctx.send.await_args.args[0]

    ctx = _fake_ctx(guild, FakeMember(guild, user_id=2, role_names=["Admin"]))
    await cog.onboarding_panel_cmd.callback(cog, ctx)
    kwargs = ctx.send.await_args.kwargs
    assert isinstance(kwargs["view"], OnboardingPanelView)
    assert "clubhub:onboarding_team_roles" not in _custom_ids(kwargs["view"])
    text = f"{kwargs['embed'].title} {kwargs['embed'].description}".lower()
    assert "committee" not in text
    assert "team" not in text
    await db.close()


async def test_core_member_can_toggle_team_roles(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild(["Core Committee", "Photography"])
    core = FakeMember(guild, role_names=["Core Committee"])
    held, denied = await cog.apply_team_role_toggle(core, ["Photography"])
    assert held == ["Photography"] and denied == []
    await db.close()
