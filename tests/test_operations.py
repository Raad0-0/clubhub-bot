"""Unit tests for Phase 4 club operations (fakes only; no live Discord)."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from clubhub.cogs.operations_cog import (
    OperationsCog,
    budget_csv,
    budget_totals,
    format_bdt,
    parse_amount_paisa,
    parse_local_datetime,
    split_options,
    valid_resource_url,
    voter_key,
)
from clubhub.config import AppConfig, load_config
from clubhub.database import DatabaseManager


# -- fakes --------------------------------------------------------------------

class FakeRole:
    def __init__(self, name, role_id):
        self.name = name
        self.id = role_id


class FakeChannel:
    _next_id = 5000

    def __init__(self, name):
        FakeChannel._next_id += 1
        self.name = name
        self.id = FakeChannel._next_id
        self.sent = []

    async def send(self, content=None, embed=None, view=None, **kwargs):
        message = SimpleNamespace(
            id=900000 + len(self.sent) + self.id, content=content,
            embed=embed, view=view, kwargs=kwargs)
        self.sent.append(message)
        return message


class FakeMember:
    def __init__(self, guild, user_id, name="Member", role_names=()):
        self.guild = guild
        self.id = user_id
        self.display_name = name
        self.bot = False
        self.guild_permissions = SimpleNamespace(administrator=False)
        self.roles = [guild.role(n) for n in role_names]
        self.mention = f"<@{user_id}>"
        self.dms = []

    async def send(self, text):
        self.dms.append(text)


class FakeGuild:
    def __init__(self, guild_id=777):
        self.id = guild_id
        self.roles = []
        self.members = {}
        self.text_channels = []

    def role(self, name):
        for r in self.roles:
            if r.name == name:
                return r
        role = FakeRole(name, 1000 + len(self.roles))
        self.roles.append(role)
        return role

    def add_member(self, user_id, name="Member", role_names=()):
        member = FakeMember(self, user_id, name, role_names)
        self.members[user_id] = member
        return member

    def get_member(self, user_id):
        return self.members.get(user_id)

    def add_channel(self, name):
        channel = FakeChannel(name)
        self.text_channels.append(channel)
        return channel

    def get_channel(self, channel_id):
        return next((c for c in self.text_channels if c.id == channel_id), None)


async def _cog(tmp_path, config=None):
    db = DatabaseManager(db_path=str(tmp_path / "test.db"))
    await db.connect()
    bot = MagicMock()
    bot.config = config or AppConfig(discord_token="test-token")
    bot.db = db
    cog = OperationsCog.__new__(OperationsCog)
    cog.bot = bot
    cog.config = bot.config
    cog.db = db
    cog.cfg = bot.config.operations
    cog.tz = ZoneInfo(cog.cfg.timezone)
    return cog, db


def _guild_with_people():
    guild = FakeGuild()
    core = guild.add_member(1, "Core Person", ["Core Committee", "Committee"])
    committee = guild.add_member(2, "Committee Person", ["Committee"])
    other_committee = guild.add_member(3, "Other Committee", ["Committee"])
    general = guild.add_member(4, "General Member", ["Members"])
    admin = guild.add_member(5, "Admin Person", ["Admin"])
    return guild, core, committee, other_committee, general, admin


# -- pure helpers ---------------------------------------------------------------

def test_money_parse_and_format_no_floats():
    assert parse_amount_paisa("1250") == 125000
    assert parse_amount_paisa("1,250.50") == 125050
    assert parse_amount_paisa("৳500") == 50000
    assert parse_amount_paisa("0.10") == 10
    assert parse_amount_paisa("1.234") is None  # sub-paisa rejected
    assert parse_amount_paisa("-5") is None
    assert parse_amount_paisa("0") is None
    assert parse_amount_paisa("abc") is None
    assert format_bdt(125050) == "৳1,250.50"
    assert format_bdt(50000) == "৳500"
    assert format_bdt(-150) == "-৳1.50"


def test_budget_totals_and_csv_exclude_voided():
    entries = [
        {"id": 1, "kind": "income", "amount_paisa": 100000,
         "category": "Sponsorship", "entry_date": "2026-12-01",
         "note": "", "created_by_name": "A", "voided_by_id": None,
         "void_reason": None},
        {"id": 2, "kind": "expense", "amount_paisa": 25050,
         "category": "Food", "entry_date": "2026-12-02", "note": "lunch",
         "created_by_name": "B", "voided_by_id": None, "void_reason": None},
        {"id": 3, "kind": "expense", "amount_paisa": 99900,
         "category": "Food", "entry_date": "2026-12-03", "note": "oops",
         "created_by_name": "B", "voided_by_id": 1,
         "void_reason": "duplicate"},
    ]
    totals = budget_totals(entries)
    assert totals["income_paisa"] == 100000
    assert totals["expense_paisa"] == 25050
    assert totals["balance_paisa"] == 74950
    assert totals["by_category"] == {"Sponsorship": 100000, "Food": -25050}
    csv_text = budget_csv(entries)
    assert "250.50" in csv_text and "duplicate" in csv_text


def test_parse_local_datetime_dhaka():
    tz = ZoneInfo("Asia/Dhaka")
    parsed = parse_local_datetime("2026-12-20 18:00", tz)
    assert parsed == datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    date_only = parse_local_datetime("2026-12-20", tz)
    assert date_only.astimezone(tz).hour == 23  # deadline = end of day
    assert parse_local_datetime("20/12/2026", tz) is None
    assert parse_local_datetime("", tz) is None


def test_url_and_options_and_voter_key():
    assert valid_resource_url("https://example.com/doc")
    assert valid_resource_url("http://example.com")
    assert not valid_resource_url("javascript:alert(1)")
    assert not valid_resource_url("ftp://example.com")
    assert not valid_resource_url("example.com")
    assert split_options("Alice | Bob | alice") == ["Alice", "Bob"]
    key_a = voter_key("token", 1, 2, 42)
    assert key_a == voter_key("token", 1, 2, 42)
    assert key_a != voter_key("token", 1, 2, 43)
    assert key_a != voter_key("other-token", 1, 2, 42)
    assert "42" not in key_a[:8]  # not a plain encoding of the user id


def test_operations_config_defaults_and_override(tmp_path):
    cfg = AppConfig(discord_token="x").operations
    assert cfg.meeting_notes_channel == "meeting-notes"
    assert cfg.announcement_approval_channel == "announcement-approval"
    assert cfg.announcement_allow_self_approval is True
    # Phase 5: approval optional/off by default (direct posting)
    assert cfg.announcement_approval_enabled is False
    assert cfg.election_eligible_role == "Committee"
    assert "Sponsorship" in cfg.budget_categories

    path = tmp_path / "config.yaml"
    path.write_text(
        "operations:\n  announcement_allow_self_approval: false\n"
        "  budget_categories: [Event, Other]\n", encoding="utf-8")
    loaded = load_config(path)
    assert loaded.operations.announcement_allow_self_approval is False
    assert loaded.operations.budget_categories == ["Event", "Other"]
    assert loaded.operations.meeting_notes_channel == "meeting-notes"


# -- meetings + tasks -------------------------------------------------------------

@pytest.mark.asyncio
async def test_meeting_lifecycle_and_action_items(tmp_path):
    cog, db = await _cog(tmp_path)
    guild, core, committee, other, general, admin = _guild_with_people()
    notes_channel = guild.add_channel("meeting-notes")
    guild.add_channel("bot-log")

    ok, _ = await cog.start_meeting(guild, general, "Nope")
    assert not ok  # general members cannot run meetings

    ok, msg = await cog.start_meeting(
        guild, committee, "Weekly", "Budget, Fest", channel=notes_channel)
    assert ok and "#1" in msg
    assert (await cog.meeting_checkin(guild, committee, 1))[0]
    assert "already" in (await cog.meeting_checkin(guild, committee, 1))[1]
    assert (await cog.meeting_checkin(guild, other, 1))[0]

    ok, msg = await cog.finish_meeting(
        guild, core, 1, notes="Good meeting", decisions="Hold fest in Jan",
        action_lines=(f"Book hall | {other.id} | 2026-12-25\n"
                      f"Impossible | {general.id} | 2026-12-25"))
    assert ok and "2 attended" in msg and "Skipped" in msg
    # Minutes posted to meeting-notes (2nd message there: start + minutes)
    assert len(notes_channel.sent) == 2
    assert "Minutes" in notes_channel.sent[1].content
    assert "Hold fest in Jan" in notes_channel.sent[1].content
    # Action item became a task owned by the committee member
    tasks = await db.list_tasks(guild.id, assignee_id=other.id)
    assert len(tasks) == 1 and tasks[0]["meeting_id"] == 1
    # Ending twice is refused
    assert not (await cog.finish_meeting(guild, core, 1))[0]
    assert len(await db.list_meetings(guild.id)) == 1


@pytest.mark.asyncio
async def test_task_gates_and_overdue_nudge_claim(tmp_path):
    cog, db = await _cog(tmp_path)
    guild, core, committee, other, general, admin = _guild_with_people()

    # Assignee must be Committee; creator must be Committee
    assert not (await cog.create_task(guild, committee, "X", general))[0]
    assert not (await cog.create_task(guild, general, "X", committee))[0]
    ok, msg = await cog.create_task(
        guild, committee, "Poster", other, deadline_text="2020-01-01")
    assert ok

    # Only assignee or Core completes
    assert not (await cog.complete_task(guild, committee, 1))[0]

    # Overdue nudge: once per day, DB-claimed
    from datetime import date
    sent = await cog.run_overdue_nudges(guild, today=date(2026, 12, 16))
    assert sent == 1 and len(other.dms) == 1
    sent = await cog.run_overdue_nudges(guild, today=date(2026, 12, 16))
    assert sent == 0 and len(other.dms) == 1  # same day: no repeat
    sent = await cog.run_overdue_nudges(guild, today=date(2026, 12, 17))
    assert sent == 1 and len(other.dms) == 2  # next day: nudged again

    assert (await cog.complete_task(guild, other, 1))[0]
    assert not (await cog.complete_task(guild, other, 1))[0]  # already done
    sent = await cog.run_overdue_nudges(guild, today=date(2026, 12, 18))
    assert sent == 0  # done tasks are never nudged


# -- polls & elections --------------------------------------------------------------

@pytest.mark.asyncio
async def test_poll_vote_hide_close_and_change(tmp_path):
    cog, db = await _cog(tmp_path)
    guild, core, committee, other, general, admin = _guild_with_people()
    channel = guild.add_channel("general")

    assert not (await cog.create_poll(guild, general, "Q?", ["A", "B"]))[0]
    ok, _ = await cog.create_poll(guild, committee, "Lunch?", ["Biriyani", "Pizza"],
                                  channel=channel)
    assert ok
    assert (await cog.cast_vote(guild, general, 1, [0]))[0]  # open poll
    assert (await cog.cast_vote(guild, other, 1, [1]))[0]
    # Vote change allowed by default; counts move, turnout stays 2
    assert (await cog.cast_vote(guild, other, 1, [0]))[0]
    # Results hidden from everyone incl. creator while open
    ok, text = await cog.poll_results_text(guild, committee, 1)
    assert ok and "hidden" in text and "Biriyani: **" not in text
    # Only creator/Core closes
    assert not (await cog.close_poll(guild, general, 1))[0]
    ok, text = await cog.close_poll(guild, committee, 1)
    assert ok and "Biriyani: **2**" in text and "Turnout: **2**" in text
    assert not (await cog.cast_vote(guild, core, 1, [1]))[0]  # closed
    assert not (await cog.close_poll(guild, core, 1))[0]  # double close


@pytest.mark.asyncio
async def test_election_eligibility_anonymity_and_no_change_config(tmp_path):
    config = AppConfig(discord_token="test-token")
    config.operations.election_allow_vote_change = False
    cog, db = await _cog(tmp_path, config)
    guild, core, committee, other, general, admin = _guild_with_people()

    ok, _ = await cog.create_poll(guild, core, "President?",
                                  ["Alice", "Bob"], kind="election")
    assert ok
    # General member ineligible; Committee eligible
    assert not (await cog.cast_vote(guild, general, 1, [0]))[0]
    assert (await cog.cast_vote(guild, committee, 1, [0]))[0]
    # Double vote refused when change is disabled
    ok, msg = await cog.cast_vote(guild, committee, 1, [1])
    assert not ok and "already voted" in msg
    assert (await cog.cast_vote(guild, other, 1, [0]))[0]

    # Anonymity: ballots carry no user_id; participation is separate
    ballots = await db._ops_all("SELECT * FROM poll_ballots", ())
    assert ballots and all("user_id" not in b for b in ballots)
    assert all(str(committee.id) != b["voter_key"] for b in ballots)
    assert await db.get_poll_turnout(1) == 2

    # Interim results hidden even from Core/creator
    ok, text = await cog.poll_results_text(guild, core, 1)
    assert "hidden" in text and "Alice: **" not in text
    ok, text = await cog.close_poll(guild, core, 1)
    assert ok and "Alice: **2**" in text
    assert "Committee Person" not in text  # no voter->choice display


@pytest.mark.asyncio
async def test_poll_auto_close_worker_claim(tmp_path):
    cog, db = await _cog(tmp_path)
    guild, core, committee, other, general, admin = _guild_with_people()
    channel = guild.add_channel("general")
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    poll_id = await db.create_poll(guild.id, "poll", "Old?", ["A", "B"],
                                   committee.id, closes_at=past,
                                   channel_id=channel.id)
    due = await db.get_due_polls(datetime.now(timezone.utc).isoformat())
    assert [p["id"] for p in due] == [poll_id]
    ok, _ = await cog.close_poll(guild, None, poll_id, system=True)
    assert ok and channel.sent  # results posted
    assert not (await cog.close_poll(guild, None, poll_id, system=True))[0]


# -- announcement approval ------------------------------------------------------------

@pytest.mark.asyncio
async def test_announcement_flow_everyone_two_step(tmp_path):
    config = AppConfig(discord_token="test-token")
    config.operations.announcement_approval_enabled = True
    cog, db = await _cog(tmp_path, config)
    guild, core, committee, other, general, admin = _guild_with_people()
    approval = guild.add_channel("announcement-approval")
    target = guild.add_channel("announcements")
    guild.add_channel("bot-log")

    assert not (await cog.draft_announcement(guild, general, "T", "B"))[0]
    ok, msg = await cog.draft_announcement(
        guild, committee, "Fest!", "Join us", mention_everyone=True)
    assert ok and approval.sent

    # Committee cannot approve; Core hits the @everyone two-step first
    assert not (await cog.approve_announcement(guild, other, 1))[0]
    ok, msg = await cog.approve_announcement(guild, core, 1)
    assert not ok and msg.startswith("CONFIRM_EVERYONE:")
    assert not target.sent  # nothing posted before confirmation
    ok, msg = await cog.approve_announcement(
        guild, core, 1, confirm_everyone=True)
    assert ok and target.sent
    assert target.sent[0].content == "@everyone"
    assert target.sent[0].kwargs["allowed_mentions"].everyone is True
    row = await db.get_announcement(guild.id, 1)
    assert row["status"] == "posted" and row["decided_by_id"] == core.id
    # Decided drafts cannot be re-approved
    assert not (await cog.approve_announcement(guild, core, 1))[0]


@pytest.mark.asyncio
async def test_announcement_missing_channel_reject_and_self_approval(tmp_path):
    config = AppConfig(discord_token="test-token")
    config.operations.announcement_approval_enabled = True
    config.operations.announcement_allow_self_approval = False
    cog, db = await _cog(tmp_path, config)
    guild, core, committee, other, general, admin = _guild_with_people()
    guild.add_channel("announcements")
    guild.add_channel("bot-log")

    # Missing approval channel: tell the user, never crash, save nothing
    ok, msg = await cog.draft_announcement(guild, committee, "T", "B")
    assert not ok and "announcement-approval" in msg
    assert await db.get_announcement(guild.id, 1) is None

    guild.add_channel("announcement-approval")
    ok, _ = await cog.draft_announcement(guild, core, "Mine", "Body")
    assert ok
    # Self-approval blocked by config; another Core/Admin path: admin ok
    ok, msg = await cog.approve_announcement(guild, core, 1)
    assert not ok and "Self-approval" in msg
    # Reject with reason DMs the drafter
    ok, _ = await cog.reject_announcement(guild, admin, 1, "Needs date")
    assert ok and core.dms and "Needs date" in core.dms[0]
    row = await db.get_announcement(guild.id, 1)
    assert row["status"] == "rejected" and row["decision_reason"] == "Needs date"


# -- budget -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_budget_permissions_void_and_summary(tmp_path):
    cog, db = await _cog(tmp_path)
    guild, core, committee, other, general, admin = _guild_with_people()
    guild.add_channel("bot-log")

    assert not (await cog.add_budget(guild, general, "income", "500",
                                     "Sponsorship"))[0]
    assert (await cog.add_budget(guild, committee, "income", "10,000",
                                 "sponsorship", "Title sponsor"))[0]
    assert (await cog.add_budget(guild, committee, "expense", "1250.50",
                                 "Food", "Lunch"))[0]
    assert not (await cog.add_budget(guild, committee, "expense", "10",
                                     "Yachts"))[0]  # unknown category
    assert not (await cog.add_budget(guild, committee, "expense", "-10",
                                     "Food"))[0]

    # Committee adds but cannot view or void; Core views and voids
    assert not (await cog.budget_summary_text(guild, committee))[0]
    assert not (await cog.void_budget(guild, committee, 2, "x"))[0]
    ok, text = await cog.budget_summary_text(guild, core)
    assert ok and "৳10,000" in text and "৳8,749.50" in text
    assert (await cog.void_budget(guild, core, 2, "wrong amount"))[0]
    ok, text = await cog.budget_summary_text(guild, core)
    assert "Balance: **৳10,000**" in text
    # Voided entry still in CSV (never hard-deleted)
    ok, csv_text = await cog.budget_csv_text(guild, admin)
    assert ok and "wrong amount" in csv_text
    assert not (await cog.budget_csv_text(guild, committee))[0]


# -- booking -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_booking_overlap_cancel_and_reminder_claim(tmp_path):
    cog, db = await _cog(tmp_path)
    guild, core, committee, other, general, admin = _guild_with_people()

    assert not (await cog.add_item(guild, committee, "Camera"))[0]
    assert (await cog.add_item(guild, core, "Camera", "equipment"))[0]
    assert not (await cog.add_item(guild, core, "camera"))[0]  # duplicate
    assert (await cog.add_item(guild, admin, "Room 101", "room"))[0]

    assert not (await cog.book(guild, general, "Camera",
                               "2026-12-20 10:00", "2026-12-20 12:00"))[0]
    ok, _ = await cog.book(guild, committee, "Camera",
                           "2026-12-20 10:00", "2026-12-20 12:00", "Shoot")
    assert ok
    # Overlap rejected with who/when
    ok, msg = await cog.book(guild, other, "Camera",
                             "2026-12-20 11:00", "2026-12-20 13:00")
    assert not ok and f"<@{committee.id}>" in msg
    # Back-to-back is fine; different item is fine
    assert (await cog.book(guild, other, "Camera",
                           "2026-12-20 12:00", "2026-12-20 13:00"))[0]
    assert (await cog.book(guild, other, "Room 101",
                           "2026-12-20 11:00", "2026-12-20 12:00"))[0]
    assert not (await cog.book(guild, other, "Camera",
                               "2026-12-20 13:00", "2026-12-20 12:00"))[0]

    # Cancel: only booker or Core
    assert not (await cog.cancel_booking(guild, other, 1))[0]
    assert (await cog.cancel_booking(guild, core, 1))[0]
    # Freed slot can be rebooked
    assert (await cog.book(guild, other, "Camera",
                           "2026-12-20 10:30", "2026-12-20 11:30"))[0]

    # Reminder claim: booking starting within the lead window, once only
    soon = datetime.now(timezone.utc) + timedelta(minutes=30)
    later = soon + timedelta(hours=1)
    await db.create_booking(guild.id, 1, committee.id, "C",
                            soon.isoformat(), later.isoformat(), "Soon")
    assert await cog.run_booking_reminders(guild) == 1
    assert await cog.run_booking_reminders(guild) == 0  # claimed already
    assert committee.dms and "Camera" in committee.dms[0]


# -- resources -----------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_resources_add_search_remove_and_url_validation(tmp_path):
    cog, db = await _cog(tmp_path)
    guild, core, committee, other, general, admin = _guild_with_people()

    assert not (await cog.add_resource(guild, general, "X",
                                       "https://example.com"))[0]
    assert not (await cog.add_resource(guild, committee, "Evil",
                                       "javascript:alert(1)"))[0]
    assert (await cog.add_resource(
        guild, committee, "Android Basics", "https://example.com/android",
        "App Dev", "Kotlin starter"))[0]
    assert (await cog.add_resource(
        guild, other, "ML Slides", "https://example.com/ml",
        "AI/ML", "Intro deck"))[0]

    # Everyone can browse/search
    rows = await db.search_resources(guild.id, keyword="kotlin")
    assert [r["title"] for r in rows] == ["Android Basics"]
    rows = await db.search_resources(guild.id, category="ai/ml")
    assert [r["title"] for r in rows] == ["ML Slides"]
    assert len(await db.search_resources(guild.id)) == 2

    # Remove: adder or Core only
    assert not (await cog.remove_resource(guild, other, 1))[0]
    assert (await cog.remove_resource(guild, core, 1))[0]
    assert (await cog.remove_resource(guild, other, 2))[0]
    assert await db.search_resources(guild.id) == []
