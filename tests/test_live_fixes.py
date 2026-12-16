"""Regression tests for 2026-12-16 live-test bugs (fakes only)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from discord.ext import commands

from clubhub.bot import ClubHubBot
from clubhub.cogs.events_cog import EventDetailManageView, EventsCog
from clubhub.cogs.operations_cog import (
    OperationsCog, parse_budget_text, parse_poll_text)
from clubhub.cogs.onboarding_cog import (
    OnboardingCog, directory_csv, directory_row, filter_directory,
    format_directory_page, parse_directory_args)
from clubhub.cogs.support_cog import SatisfactionView, SupportCog
from clubhub.config import AppConfig, load_config
from clubhub.database import DatabaseManager
from tests.test_events_phase3 import FakeGuild as EventGuild, _cog as _events_cog, _event
from tests.test_operations import FakeGuild as OpsGuild, _cog as _ops_cog, _guild_with_people
from tests.test_onboarding import (
    FakeGuild as OnboardingGuild, FakeMember as OnboardingMember,
    _cog as _onboarding_cog)
from tests.test_support import FakeGuild as SupportGuild, _cog as _support_cog


class FakeCtx:
    def __init__(self, guild, author, channel):
        self.guild = guild
        self.author = author
        self.channel = channel
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)
        return SimpleNamespace(id=1, content=content)


# 1. Satisfaction: real IDs are TICKET-0001 (uppercase prefix) -------------

@pytest.mark.asyncio
async def test_satisfaction_exact_live_flow_uppercase_ticket_id(tmp_path):
    cog, db = await _support_cog(tmp_path)
    guild = SupportGuild()
    requester = guild.add_member(5, "General", ["Members"])
    support = guild.add_member(3, "Support", ["Support"])
    guild.add_channel("ticket-archive")
    # Production prefix from config.example.yaml is "TICKET".
    ticket_id = await db.get_next_ticket_id(777, prefix="TICKET")
    assert ticket_id == "TICKET-0001"
    await db.create_ticket(
        ticket_id=ticket_id, guild_id=777, requester_id=5,
        requester_name="General", category_key="study_help",
        category_name="Study Help", subject="TEST", description="live",
        review_channel_id=None)
    ticket = await db.get_ticket(ticket_id)

    # Close -> prompt DM
    assert await cog.prompt_satisfaction(guild, ticket)
    assert len(requester.dms) == 1
    dm = requester.dms[0]
    assert dm.embed.footer.text == "ticket TICKET-0001"

    # Click 5 stars on that exact DM
    replies = []

    async def send_message(content=None, **kwargs):
        replies.append(content)

    interaction = SimpleNamespace(
        user=requester,
        message=SimpleNamespace(embeds=[dm.embed], content=""),
        response=SimpleNamespace(send_message=send_message))
    view = SatisfactionView(cog)
    await view._rate(interaction, 5)
    assert replies and "You rated it 5" in replies[0], replies

    row = await db.get_rating("ticket-0001")  # lower-case lookup too
    assert row is not None and row["rating"] == 5
    ok, text = await cog.satisfaction_text(support, guild)
    assert ok and "5.00" in text


# 2/3. Poll & budget syntax + no silent failure ------------------------------

def test_parse_poll_and_budget_live_syntaxes():
    assert parse_poll_text("TEST poll? | Yes | No") == (
        "TEST poll?", ["Yes", "No"], "")
    assert parse_poll_text("TEST poll? ; Yes ; No") is None  # options in one segment
    assert parse_poll_text("TEST poll? ; Yes | No")[1] == ["Yes", "No"]
    assert parse_poll_text("nonsense") is None
    cats = ["Food", "Other", "Student Development"]
    assert parse_budget_text("1 Other TEST entry", cats) == (
        "1", "Other", "TEST entry")
    assert parse_budget_text("1 ; Other ; TEST entry", cats) == (
        "1", "Other", "TEST entry")
    assert parse_budget_text("500 Student Development snacks", cats) == (
        "500", "Student Development", "snacks")
    assert parse_budget_text("1", cats) is None


@pytest.mark.asyncio
async def test_poll_and_budget_commands_reply_and_record(tmp_path):
    cog, db = await _ops_cog(tmp_path)
    guild, core, committee, _other, _general, _admin = _guild_with_people()
    channel = guild.add_channel("bot-testing")
    ctx = FakeCtx(guild, committee, channel)

    # Exact live-test inputs (aliases + pipe/semicolon forms)
    await OperationsCog.poll_create_cmd.callback(
        cog, ctx, text="TEST poll? | Yes | No")
    assert ctx.sent[-1] and "created" in ctx.sent[-1]
    await OperationsCog.poll_create_cmd.callback(cog, ctx, text="bad syntax")
    assert "Usage:" in ctx.sent[-1]

    await OperationsCog.budget_expense_cmd.callback(
        cog, ctx, text="1 Other TEST entry")
    assert "Entry" in ctx.sent[-1]
    await OperationsCog.budget_expense_cmd.callback(
        cog, ctx, text="1 ; Other ; TEST entry")
    assert "Entry" in ctx.sent[-1]
    entries = await db.list_budget_entries(guild.id)
    assert len(entries) == 2
    assert all(e["category"] == "Other" for e in entries)

    # Invalid category replies listing valid categories
    await OperationsCog.budget_expense_cmd.callback(
        cog, ctx, text="1 Nonsense TEST")
    assert "Category must be one of" in ctx.sent[-1]
    assert "Other" in ctx.sent[-1]
    # Missing args reply with usage, not silence
    await OperationsCog.budget_expense_cmd.callback(cog, ctx, text="")
    assert "Usage:" in ctx.sent[-1]
    await OperationsCog.budget_add_cmd.callback(cog, ctx, kind="", text="")
    assert "Usage:" in ctx.sent[-1]


@pytest.mark.asyncio
async def test_unknown_command_and_bad_args_reply_not_silent():
    bot = ClubHubBot.__new__(ClubHubBot)
    bot.config = AppConfig(discord_token="x")
    sent = []

    async def send(content=None, **kwargs):
        sent.append(content)

    async def fake_poll(ctx):
        pass

    bot.all_commands = {}
    # Minimal command registry for suggestion lookup
    cmd = commands.Command(fake_poll, name="poll_create", aliases=["poll"])
    bot.walk_commands = lambda: [cmd]
    ctx = SimpleNamespace(
        invoked_with="pol", command=None, send=send, author=None)
    await ClubHubBot.on_command_error(
        bot, ctx, commands.CommandNotFound("pol"))
    assert sent and "Unknown command" in sent[-1] and "!poll" in sent[-1]

    ctx2 = SimpleNamespace(
        invoked_with="poll_create", command=cmd, send=send, author=None)
    await ClubHubBot.on_command_error(
        bot, ctx2, commands.MissingRequiredArgument(
            SimpleNamespace(name="text", displayed_name=None)))
    assert "Usage:" in sent[-1]


# 4. Check-in from manage dashboard -------------------------------------------

def _organizer():
    return SimpleNamespace(
        id=1, display_name="Organizer", bot=False,
        guild_permissions=SimpleNamespace(administrator=True),
        roles=[])


@pytest.mark.asyncio
async def test_manage_view_open_checkin_button(tmp_path):
    cog, db, _users = await _events_cog(tmp_path)
    guild = EventGuild()
    start = datetime.now(timezone.utc) + timedelta(hours=2)
    event = await _event(db, start, status="published")

    view = EventDetailManageView(cog, event["event_id"])
    labels = [getattr(c, "label", "") for c in view.children]
    assert "Open Check-In" in labels

    followups = []

    async def send_message(content=None, **kwargs):
        pass

    async def edit_message(**kwargs):
        pass

    async def followup_send(content=None, **kwargs):
        followups.append(content)

    interaction = SimpleNamespace(
        user=_organizer(), guild=guild,
        response=SimpleNamespace(send_message=send_message,
                                 edit_message=edit_message),
        followup=SimpleNamespace(send=followup_send))
    await view.open_checkin_btn.callback(interaction)
    stored = await db.get_event_for_guild(event["event_id"], guild.id)
    assert stored["checkin_opened_at"]
    assert followups and "Check-in open" in followups[0]
    assert "Code word" in followups[0]
    assert view.open_checkin_btn.disabled
    assert "Open ✅" in view.open_checkin_btn.label


# 5. Native Scheduled Event warning surfaced on publish -----------------------

def _publish_channel(cog, guild):
    import discord as _discord
    channel = MagicMock(spec=_discord.TextChannel)
    channel.id = 42
    channel.name = "events"
    channel.mention = "#events"
    channel.send = AsyncMock(return_value=SimpleNamespace(id=4242))
    guild.text_channels = [channel]
    cog._resolve_channel = lambda g, ref: channel
    return channel


@pytest.mark.asyncio
async def test_publish_surfaces_native_sync_failure(tmp_path):
    cog, db, _users = await _events_cog(tmp_path)
    guild = EventGuild()
    _publish_channel(cog, guild)
    guild.create_error = RuntimeError("Missing Permissions")
    start = datetime.now(timezone.utc) + timedelta(hours=2)
    event = await _event(db, start, status="draft",
                         location="VC #Auditorium")
    result = await cog.publish_event_to_channel(guild, event["event_id"])
    assert result["success"] is True
    assert result["native_scheduled_event"] is False
    assert result["native_warning"]
    assert "Events tab" in result["native_warning"]
    assert "Manage Events" in result["native_warning"]


@pytest.mark.asyncio
async def test_publish_native_success_no_warning(tmp_path):
    cog, db, _users = await _events_cog(tmp_path)
    guild = EventGuild()
    _publish_channel(cog, guild)
    start = datetime.now(timezone.utc) + timedelta(hours=2)
    event = await _event(db, start, status="draft",
                         location="VC #Auditorium")
    result = await cog.publish_event_to_channel(guild, event["event_id"])
    assert result["success"] is True
    assert result["native_scheduled_event"] is True
    assert result["native_warning"] is None
    # External location string passed through (not a real VC lookup)
    assert guild.created_kwargs["location"] == "VC #Auditorium"


# 6. Member directory ----------------------------------------------------------

def _directory_rows(n=30):
    rows = []
    for i in range(n):
        rows.append(directory_row(
            f"Member {i:02d} With A Very Long Display Name",
            ["Committee", "Photography"] if i % 3 == 0 else ["Members"],
            ["AI/ML", "Competitive Programming"] if i % 2 == 0
            else ["App Dev"]))
    return rows


def test_directory_format_truncation_pagination_filter_csv():
    rows = _directory_rows(30)
    text, page, total = format_directory_page(rows, page=1)
    assert total == 2 and page == 1
    assert text.count("Member 0") + text.count("Member 1") + text.count("Member 2") == 25
    assert "…" in text  # long names truncated
    assert "Comm,Photo" in text and "AI/ML,CP" in text
    text2, page2, _ = format_directory_page(rows, page=99)
    assert page2 == 2 and text2.count("Member 2") == 5
    text0, page0, _ = format_directory_page(rows, page=0)
    assert page0 == 1
    assert len(filter_directory(rows, "AI/ML")) == 15
    assert len(filter_directory(rows, "committee")) == 10
    assert len(filter_directory(rows, "member 07")) == 1
    assert parse_directory_args("AI/ML 2") == ("AI/ML", 2)
    assert parse_directory_args("2") == ("", 2)
    assert parse_directory_args("committee") == ("committee", 1)
    csv_text = directory_csv(rows[:2])
    assert csv_text.splitlines()[0] == "name,roles,interests"
    assert "Committee; Photography" in csv_text
    assert "AI/ML; Competitive Programming" in csv_text


@pytest.mark.asyncio
async def test_members_command_gating_and_table(tmp_path):
    cog, db = await _onboarding_cog(tmp_path)
    guild = OnboardingGuild(
        ["Members", "Committee", "Core Committee", "Photography"])
    committee = OnboardingMember(guild, 1, "Raad", ["Committee"])
    general = OnboardingMember(guild, 2, "General", ["Members"])
    other = OnboardingMember(guild, 3, "Ayesha", ["Members", "Photography"])
    guild.members = [committee, general, other]
    await db.set_member_interests(777, 1, ["AI/ML", "App Dev"])
    await db.set_member_interests(777, 3, ["Design"])

    ok, text, rows, _page = await cog.members_text(committee, guild)
    assert ok and "Members (3)" in text and "Raad" in text
    assert "AI/ML,App" in text
    # Sorted by name
    assert [r["name"] for r in rows] == ["Ayesha", "General", "Raad"]
    ok, text, rows, _ = await cog.members_text(committee, guild, "AI/ML")
    assert ok and len(rows) == 1 and rows[0]["name"] == "Raad"
    ok, _text, rows, _ = await cog.members_text(committee, guild, "committee")
    assert ok and len(rows) == 1
    # General member gated out
    ok, text, rows, _ = await cog.members_text(general, guild)
    assert not ok and "Committee/Core/Admin" in text and rows == []
