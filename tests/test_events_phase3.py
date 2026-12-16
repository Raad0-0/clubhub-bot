"""Phase 3 events-complete tests (fakes only; no live Discord)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import unquote

import discord
import pytest

from clubhub.cogs.events_cog import EventsCog
from clubhub.config import AppConfig, load_config
from clubhub.database import DatabaseManager
from clubhub.services.event_calendar import (
    build_ics,
    google_calendar_url,
    parse_event_start,
)

NOW = datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)
GUILD_ID = 777


class FakeScheduledEvent:
    def __init__(self, event_id=555, status=discord.EventStatus.scheduled):
        self.id = event_id
        self.status = status
        self.user_count = 7
        self.edited = None
        self.cancelled = False
        self.deleted = False
        self.ended = False

    async def edit(self, **kwargs):
        self.edited = kwargs
        return self

    async def cancel(self, reason=None):
        self.cancelled = True
        return self

    async def delete(self, reason=None):
        self.deleted = True

    async def end(self, reason=None):
        self.ended = True
        return self


class FakeGuild:
    def __init__(self, guild_id=GUILD_ID):
        self.id = guild_id
        self.name = "UIU App Forum Community"
        self.text_channels = []
        self.scheduled = {}
        self.created_kwargs = None
        self.create_error = None

    def get_channel(self, channel_id):
        return None

    def get_scheduled_event(self, scheduled_id):
        return self.scheduled.get(scheduled_id)

    async def fetch_scheduled_event(self, scheduled_id):
        found = self.scheduled.get(scheduled_id)
        if found is None:
            raise discord.NotFound(MagicMock(status=404), "unknown event")
        return found

    async def create_scheduled_event(self, **kwargs):
        if self.create_error:
            raise self.create_error
        self.created_kwargs = kwargs
        created = FakeScheduledEvent(999)
        self.scheduled[999] = created
        return created


class FakeUser:
    def __init__(self, user_id, name="Member"):
        self.id = user_id
        self.display_name = name
        self.mention = f"<@{user_id}>"
        self.sent = []
        self.dm_error = None

    async def send(self, **kwargs):
        if self.dm_error:
            raise self.dm_error
        self.sent.append(kwargs)


async def _cog(tmp_path, config=None):
    db = DatabaseManager(db_path=str(tmp_path / "test.db"))
    await db.connect()
    bot = MagicMock()
    bot.config = config or AppConfig(discord_token="x")
    bot.db = db
    users = {}

    def get_user(user_id):
        return users.setdefault(user_id, FakeUser(user_id, f"User{user_id}"))

    bot.get_user = get_user
    bot.fetch_user = AsyncMock(side_effect=lambda uid: get_user(uid))
    cog = EventsCog.__new__(EventsCog)
    cog.bot = bot
    cog.config = bot.config
    cog.db = db
    return cog, db, users


async def _event(db, start, status="published", guild_id=GUILD_ID, **kw):
    event_id = await db.create_event(
        guild_id=guild_id, organizer_id=1, organizer_name="Org",
        title=kw.pop("title", "AI Workshop, Part 1; bring laptop"),
        description=kw.pop("description", "Line one\nLine two"),
        event_time=f"<t:{int(start.timestamp())}:F>",
        location=kw.pop("location", "Main Auditorium"),
        status=status,
        starts_at=start.isoformat(),
        **kw,
    )
    return await db.get_event(event_id)


# -- config -------------------------------------------------------------------

def test_events_config_defaults_and_old_yaml(tmp_path):
    cfg = AppConfig(discord_token="x").events
    assert cfg.native_scheduled_events is True
    assert cfg.reminder_lead_times_minutes == [1440, 60]
    assert cfg.default_timezone == "Asia/Dhaka"
    assert cfg.feedback_anonymous_comments is True
    path = tmp_path / "config.yaml"
    path.write_text(
        'events:\n  default_timezone: "UTC"\n'
        "  reminder_lead_times_minutes: [60, 15]\n"
    )
    loaded = load_config(str(path))
    assert loaded.events.default_timezone == "UTC"
    assert loaded.events.reminder_lead_times_minutes == [60, 15]
    assert loaded.events.checkin_enabled is True  # new keys default


# -- calendar helpers -----------------------------------------------------------

def test_parse_start_from_display_and_ics_gcal():
    start = datetime(2026, 12, 20, 12, 30, tzinfo=timezone.utc)
    event = {
        "event_id": 3, "title": "AI Workshop, Part 1; bring laptop",
        "description": "Line one\nLine two", "location": "Hall A, UIU",
        "event_time": f"<t:{int(start.timestamp())}:F>", "starts_at": None,
        "ends_at": None,
    }
    assert parse_event_start(event) == start
    ics = build_ics(event, now=NOW)
    assert "DTSTART:20261220T123000Z" in ics
    assert "DTEND:20261220T143000Z" in ics  # default 120 min
    assert "SUMMARY:AI Workshop\\, Part 1\\; bring laptop" in ics
    assert "DESCRIPTION:Line one\\nLine two" in ics
    assert "LOCATION:Hall A\\, UIU" in ics
    assert "\r\n" in ics
    url = google_calendar_url(event)
    assert "dates=20261220T123000Z%2F20261220T143000Z" in url
    assert "AI%20Workshop" in url
    assert unquote(url).count("Line one") == 1


def test_ics_unparseable_returns_none():
    event = {"event_id": 1, "title": "T", "event_time": "sometime soon-ish",
             "starts_at": None, "ends_at": None, "description": "",
             "location": ""}
    assert build_ics(event) is None
    assert google_calendar_url(event) is None


# -- native scheduled-event sync ------------------------------------------------

@pytest.mark.asyncio
async def test_sync_create_update_cancel_delete(tmp_path):
    cog, db, _ = await _cog(tmp_path)
    guild = FakeGuild()
    event = await _event(db, NOW + timedelta(days=2))
    assert await cog.sync_native_event(guild, event, "upsert") is True
    kwargs = guild.created_kwargs
    assert kwargs["entity_type"] == discord.EntityType.external
    assert kwargs["privacy_level"] == discord.PrivacyLevel.guild_only
    assert kwargs["location"] == "Main Auditorium"
    assert kwargs["end_time"] - kwargs["start_time"] == timedelta(hours=2)
    stored = await db.get_event(event["event_id"])
    assert stored["scheduled_event_id"] == 999

    assert await cog.sync_native_event(guild, stored, "upsert") is True
    assert guild.scheduled[999].edited["name"].startswith("AI Workshop")

    assert await cog.sync_native_event(guild, stored, "cancel") is True
    assert guild.scheduled[999].cancelled is True

    assert await cog.sync_native_event(guild, stored, "delete") is True
    assert guild.scheduled[999].deleted is True
    assert (await db.get_event(event["event_id"]))["scheduled_event_id"] is None


@pytest.mark.asyncio
async def test_sync_conclude_active_ends_scheduled_deletes(tmp_path):
    cog, db, _ = await _cog(tmp_path)
    guild = FakeGuild()
    event = await _event(db, NOW + timedelta(days=1))
    await db.set_event_scheduled_id(event["event_id"], 555, guild_id=GUILD_ID)
    event = await db.get_event(event["event_id"])
    guild.scheduled[555] = FakeScheduledEvent(
        555, status=discord.EventStatus.active
    )
    assert await cog.sync_native_event(guild, event, "conclude") is True
    assert guild.scheduled[555].ended is True


@pytest.mark.asyncio
async def test_sync_failure_isolated_and_past_skipped(tmp_path):
    cog, db, _ = await _cog(tmp_path)
    guild = FakeGuild()
    guild.create_error = discord.Forbidden(
        MagicMock(status=403), "Missing Manage Events"
    )
    event = await _event(db, NOW + timedelta(days=2))
    assert await cog.sync_native_event(guild, event, "upsert") is False
    assert (await db.get_event(event["event_id"]))["status"] == "published"

    past = await _event(db, NOW - timedelta(hours=1))
    guild.create_error = None
    guild.created_kwargs = None
    assert await cog.sync_native_event(guild, past, "upsert") is False
    assert guild.created_kwargs is None


@pytest.mark.asyncio
async def test_publish_survives_sync_failure(tmp_path):
    cog, db, _ = await _cog(tmp_path)
    guild = FakeGuild()
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 42
    channel.name = "events"
    channel.mention = "#events"
    message = SimpleNamespace(id=4242)
    channel.send = AsyncMock(return_value=message)
    guild.text_channels = [channel]
    cog._resolve_channel = lambda g, ref: channel
    guild.create_error = RuntimeError("api down")
    event = await _event(db, NOW + timedelta(days=2), status="draft")
    result = await cog.publish_event_to_channel(guild, event["event_id"])
    assert result["success"] is True
    assert (await db.get_event(event["event_id"]))["status"] == "published"


# -- reminders ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reminders_due_claim_no_double_and_maybe(tmp_path):
    cog, db, users = await _cog(tmp_path)
    start = NOW + timedelta(hours=23)  # inside 24h lead, outside 1h
    event = await _event(db, start)
    await db.set_rsvp(event["event_id"], 10, "Going G", "going",
                      guild_id=GUILD_ID)
    await db.set_rsvp(event["event_id"], 11, "Maybe M", "maybe",
                      guild_id=GUILD_ID)
    await db.set_rsvp(event["event_id"], 12, "Cant C", "cant_attend",
                      guild_id=GUILD_ID)
    assert await cog.process_event_reminders(now=NOW) == 1
    assert len(users[10].sent) == 1
    assert 11 not in users or not users[11].sent
    # Second pass (restart / overlap): claim blocks re-send.
    assert await cog.process_event_reminders(now=NOW) == 0
    assert len(users[10].sent) == 1
    # 1h lead later sends once more.
    later = start - timedelta(minutes=30)
    assert await cog.process_event_reminders(now=later) == 1
    assert len(users[10].sent) == 2


@pytest.mark.asyncio
async def test_reminders_skip_cancelled_and_collapse_leads(tmp_path):
    cog, db, users = await _cog(tmp_path)
    # Published 30 min before start: both leads due, only one DM.
    event = await _event(db, NOW + timedelta(minutes=30))
    await db.set_rsvp(event["event_id"], 10, "G", "going", guild_id=GUILD_ID)
    assert await cog.process_event_reminders(now=NOW) == 1
    assert len(users[10].sent) == 1

    cancelled = await _event(db, NOW + timedelta(hours=2),
                             status="cancelled")
    await db.set_rsvp(cancelled["event_id"], 20, "G2", "going",
                      guild_id=GUILD_ID)
    assert await cog.process_event_reminders(now=NOW) == 0


@pytest.mark.asyncio
async def test_reminder_dm_failure_logged_not_raised(tmp_path):
    cog, db, users = await _cog(tmp_path)
    event = await _event(db, NOW + timedelta(hours=2))
    await db.set_rsvp(event["event_id"], 10, "G", "going", guild_id=GUILD_ID)
    users[10] = FakeUser(10)
    users[10].dm_error = discord.Forbidden(MagicMock(status=403), "closed")
    cog.bot.get_user = lambda uid: users[uid]
    assert await cog.process_event_reminders(now=NOW) == 0
    # Claimed as failed: no retry spam on the next pass.
    assert await cog.process_event_reminders(now=NOW) == 0


# -- check-in -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_checkin_button_code_duplicate_window_gating(tmp_path):
    cog, db, _ = await _cog(tmp_path)
    guild = FakeGuild()
    start = NOW + timedelta(minutes=30)
    event = await _event(db, start)
    user = FakeUser(10, "Attendee")

    ok, msg = await cog.attempt_checkin(
        guild, user, event["event_id"], "button", now=NOW
    )
    assert not ok and "not opened" in msg

    result = await cog.open_checkin(guild, event["event_id"], code="orbit")
    assert result == {"success": True, "code": "ORBIT"}

    ok, _ = await cog.attempt_checkin(
        guild, user, event["event_id"], "code", code="wrong", now=NOW
    )
    assert not ok
    ok, msg = await cog.attempt_checkin(
        guild, user, event["event_id"], "code", code="orbit", now=NOW
    )
    assert ok
    ok, msg = await cog.attempt_checkin(
        guild, user, event["event_id"], "button", now=NOW
    )
    assert not ok and "already checked in" in msg

    # Too early (window opens 60 min before) and too late.
    early_event = await _event(db, NOW + timedelta(hours=5))
    await cog.open_checkin(guild, early_event["event_id"])
    ok, msg = await cog.attempt_checkin(
        guild, FakeUser(11), early_event["event_id"], "button", now=NOW
    )
    assert not ok and "opens" in msg
    ok, msg = await cog.attempt_checkin(
        guild, FakeUser(12), event["event_id"], "button",
        now=start + timedelta(hours=4),
    )
    assert not ok and "closed" in msg
    # Late but inside window is allowed and flagged.
    ok, msg = await cog.attempt_checkin(
        guild, FakeUser(13), event["event_id"], "button",
        now=start + timedelta(minutes=45),
    )
    assert ok and "late" in msg
    attendance = await db.get_event_attendance(event["event_id"])
    assert {r["user_id"]: r["late"] for r in attendance}[13] == 1


@pytest.mark.asyncio
async def test_checkin_guild_scope_and_status(tmp_path):
    cog, db, _ = await _cog(tmp_path)
    guild = FakeGuild()
    other = FakeGuild(guild_id=9999)
    event = await _event(db, NOW + timedelta(minutes=10))
    await cog.open_checkin(guild, event["event_id"])
    ok, _ = await cog.attempt_checkin(
        other, FakeUser(10), event["event_id"], "button", now=NOW
    )
    assert not ok
    draft = await _event(db, NOW + timedelta(minutes=10), status="draft")
    result = await cog.open_checkin(guild, draft["event_id"])
    assert result["success"] is False


# -- feedback -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_feedback_prompt_attendees_fallback_and_once(tmp_path):
    cog, db, users = await _cog(tmp_path)
    guild = FakeGuild()
    event = await _event(db, NOW - timedelta(hours=2), status="concluded")
    await db.set_rsvp(event["event_id"], 10, "G", "going", guild_id=GUILD_ID)
    await db.set_rsvp(event["event_id"], 11, "G2", "going", guild_id=GUILD_ID)
    await db.record_attendance(event["event_id"], 10, "G", "button",
                               guild_id=GUILD_ID)
    # Attendee-only when check-ins exist.
    assert await cog.send_feedback_prompts(guild, event) == 1
    assert len(users[10].sent) == 1
    assert 11 not in users or not users[11].sent
    # Concluding again must not re-prompt.
    assert await cog.send_feedback_prompts(guild, event) == 0

    fallback = await _event(db, NOW - timedelta(hours=3), status="concluded")
    await db.set_rsvp(fallback["event_id"], 11, "G2", "going",
                      guild_id=GUILD_ID)
    assert await cog.send_feedback_prompts(guild, fallback) == 1


@pytest.mark.asyncio
async def test_feedback_submit_edit_window_and_summary(tmp_path):
    cog, db, users = await _cog(tmp_path)
    guild = FakeGuild()
    event = await _event(db, NOW - timedelta(hours=2), status="concluded")
    await db.set_rsvp(event["event_id"], 10, "Alice", "going",
                      guild_id=GUILD_ID)
    await db.set_rsvp(event["event_id"], 11, "Bob", "going",
                      guild_id=GUILD_ID)
    await db.record_attendance(event["event_id"], 10, "Alice", "button",
                               guild_id=GUILD_ID)
    await cog.send_feedback_prompts(guild, event)
    alice = FakeUser(10, "Alice")
    ok, _ = await cog.submit_feedback(
        GUILD_ID, alice, event["event_id"], rating=5, now=NOW
    )
    assert ok
    ok, _ = await cog.submit_feedback(
        GUILD_ID, alice, event["event_id"], comment="Great session",
        now=NOW,
    )
    assert ok
    rows = await db.get_event_feedback(event["event_id"])
    assert len(rows) == 1 and rows[0]["rating"] == 5
    assert rows[0]["comment"] == "Great session"
    # Edit rating within window; closed window rejects.
    ok, _ = await cog.submit_feedback(
        GUILD_ID, alice, event["event_id"], rating=4, now=NOW
    )
    assert ok
    ok, msg = await cog.submit_feedback(
        GUILD_ID, alice, event["event_id"], rating=1,
        now=NOW + timedelta(days=30),
    )
    assert not ok and "closed" in msg

    fresh = await db.get_event(event["event_id"])
    embed = await cog.build_event_summary_embed(fresh, guild)
    text = "\n".join(
        f"{f.name}: {f.value}" for f in embed.fields
    )
    assert "Checked In (1)" in text and "Alice" in text
    assert "No-shows (1)" in text and "Bob" in text
    assert "4.00" in text and "Great session" in text
    # Anonymous by default: comment carries no name.
    assert "Alice: Great" not in text

    cog.config.events.feedback_anonymous_comments = False
    embed = await cog.build_event_summary_embed(fresh, guild)
    text = "\n".join(f"{f.name}: {f.value}" for f in embed.fields)
    assert "Alice: Great session" in text


@pytest.mark.asyncio
async def test_conclude_sends_feedback_and_syncs(tmp_path):
    cog, db, users = await _cog(tmp_path)
    guild = FakeGuild()
    event = await _event(db, NOW - timedelta(hours=1))
    await db.set_event_scheduled_id(event["event_id"], 555, guild_id=GUILD_ID)
    guild.scheduled[555] = FakeScheduledEvent(555)
    await db.set_rsvp(event["event_id"], 10, "G", "going", guild_id=GUILD_ID)
    result = await cog.conclude_event_action(guild, event["event_id"])
    assert result["success"] is True
    assert guild.scheduled[555].deleted is True  # scheduled -> removed
    assert len(users[10].sent) == 1  # feedback prompt


@pytest.mark.asyncio
async def test_starts_at_backfill_migration(tmp_path):
    # Simulate a pre-Phase-3 DB row: starts_at NULL, display has timestamp.
    cog, db, _ = await _cog(tmp_path)
    start = NOW + timedelta(days=3)
    event = await _event(db, start)
    async with db._connection.cursor() as cursor:
        await cursor.execute(
            "UPDATE events SET starts_at = NULL WHERE event_id = ?",
            (event["event_id"],),
        )
    await db._connection.commit()
    await db.close()
    db2 = DatabaseManager(db_path=str(tmp_path / "test.db"))
    await db2.connect()
    row = await db2.get_event(event["event_id"])
    assert row["starts_at"] == start.isoformat()
    await db2.close()
