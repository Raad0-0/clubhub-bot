"""Unit tests for Phase 5 support + dashboard (fakes only; no live Discord)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from clubhub.cogs.support_cog import (
    SupportCog,
    build_dashboard_embed,
    build_transcript_text,
    escalation_due,
    format_message_line,
    satisfaction_summary_text,
)
from clubhub.config import AppConfig, load_config
from clubhub.database import DatabaseManager

TZ = ZoneInfo("Asia/Dhaka")
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


# -- fakes --------------------------------------------------------------------

class FakeRole:
    def __init__(self, name, role_id):
        self.name = name
        self.id = role_id
        self.mention = f"<@&{role_id}>"


class FakeMessage:
    _next_id = 900000

    def __init__(self, content=None, embed=None, file=None, view=None):
        FakeMessage._next_id += 1
        self.id = FakeMessage._next_id
        self.content = content
        self.embed = embed
        self.file = file
        self.view = view
        self.deleted = False

    async def delete(self):
        self.deleted = True


class FakeChannel:
    _next_id = 6000

    def __init__(self, name, history_messages=()):
        FakeChannel._next_id += 1
        self.name = name
        self.id = FakeChannel._next_id
        self.sent = []
        self._history = list(history_messages)

    async def send(self, content=None, embed=None, file=None, view=None,
                   **kwargs):
        message = FakeMessage(content, embed, file, view)
        self.sent.append(message)
        return message

    async def history(self, limit=None, oldest_first=False):
        messages = self._history if oldest_first else list(
            reversed(self._history))
        for message in messages[:limit]:
            yield message

    async def fetch_message(self, message_id):
        for message in self.sent:
            if message.id == message_id:
                return message
        raise Exception("not found")


class FakeMember:
    def __init__(self, guild, user_id, name="Member", role_names=(),
                 dm_open=True):
        self.guild = guild
        self.id = user_id
        self.display_name = name
        self.bot = False
        self.guild_permissions = SimpleNamespace(administrator=False)
        self.roles = [guild.role(n) for n in role_names]
        self.mention = f"<@{user_id}>"
        self.dms = []
        self.dm_open = dm_open

    async def send(self, content=None, embed=None, view=None, **kwargs):
        if not self.dm_open:
            raise Exception("DMs closed")
        self.dms.append(SimpleNamespace(content=content, embed=embed,
                                        view=view))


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
        role = FakeRole(name, 2000 + len(self.roles))
        self.roles.append(role)
        return role

    def get_role(self, role_id):
        return next((r for r in self.roles if r.id == role_id), None)

    def add_member(self, user_id, name="Member", role_names=(), **kw):
        member = FakeMember(self, user_id, name, role_names, **kw)
        self.members[user_id] = member
        return member

    def get_member(self, user_id):
        return self.members.get(user_id)

    def add_channel(self, name, history_messages=()):
        channel = FakeChannel(name, history_messages)
        self.text_channels.append(channel)
        return channel

    def get_channel(self, channel_id):
        return next((c for c in self.text_channels if c.id == channel_id),
                    None)


def history_message(author_name, author_id, content, when, **kw):
    return SimpleNamespace(
        author=SimpleNamespace(display_name=author_name, id=author_id,
                               bot=kw.get("bot", False)),
        content=content, created_at=when,
        attachments=kw.get("attachments", []),
        embeds=kw.get("embeds", []), stickers=[])


async def _cog(tmp_path, config=None):
    db = DatabaseManager(db_path=str(tmp_path / "test.db"))
    await db.connect()
    bot = MagicMock()
    bot.config = config or AppConfig(discord_token="test-token")
    if not bot.config.tickets.categories:
        # AppConfig() alone has no categories; load_config supplies the
        # defaults (incl. sensitive private_concern) used in production.
        bot.config.tickets.categories = load_config(
            tmp_path / "missing.yaml").tickets.categories
    bot.db = db
    cog = SupportCog.__new__(SupportCog)
    cog.bot = bot
    cog.config = bot.config
    cog.db = db
    cog.cfg = bot.config.support
    cog.tz = ZoneInfo(cog.cfg.timezone)
    return cog, db


def _people(guild):
    core = guild.add_member(1, "Core", ["Core Committee", "Committee"])
    committee = guild.add_member(2, "Committee", ["Committee"])
    support = guild.add_member(3, "Support", ["Support"])
    hr = guild.add_member(4, "HR Person", ["HR"])
    general = guild.add_member(5, "General", ["Members"])
    return core, committee, support, hr, general


async def _ticket(db, guild_id=777, requester_id=5, category="study_help",
                  channel_id=None, review_channel_id=None):
    ticket_id = await db.get_next_ticket_id(guild_id, prefix="ticket")
    await db.create_ticket(
        ticket_id=ticket_id, guild_id=guild_id, requester_id=requester_id,
        requester_name="General", category_key=category,
        category_name="Study Help" if category == "study_help"
        else "Complaint / Private Concern",
        subject="Need help", description="Details here",
        review_channel_id=review_channel_id)
    if channel_id is not None:
        await db.accept_ticket_atomic(
            ticket_id, accepted_by_id=3, accepted_by_name="Support",
            discord_text_channel_id=channel_id)
    return await db.get_ticket(ticket_id)


# -- config -------------------------------------------------------------------

def test_support_config_defaults_and_override(tmp_path):
    cfg = AppConfig(discord_token="x").support
    assert cfg.archive_channel == "ticket-archive"
    assert cfg.private_archive_channel == "private-ticket-archive"
    assert cfg.transcript_retention_days == 0
    assert cfg.satisfaction_window_days == 7
    assert cfg.escalation_threshold_hours == 12
    assert cfg.escalation_repeat_hours == 24

    path = tmp_path / "config.yaml"
    path.write_text(
        "support:\n  escalation_threshold_hours: 6\n"
        "  archive_channel: \"archives\"\n", encoding="utf-8")
    loaded = load_config(path)
    assert loaded.support.escalation_threshold_hours == 6
    assert loaded.support.archive_channel == "archives"
    assert loaded.support.private_archive_channel == "private-ticket-archive"
    # Old config without the section keeps defaults (above) and the
    # announcement-approval toggle defaults off.
    assert loaded.operations.announcement_approval_enabled is False


# -- transcript formatting ------------------------------------------------------

def test_transcript_text_metadata_messages_attachments_deleted_author():
    ticket = {
        "ticket_id": "ticket-0001", "category_name": "Study Help",
        "category_key": "study_help", "subject": "Math",
        "description": "Stuck", "requester_name": "General",
        "requester_id": 5, "created_at": NOW.isoformat(),
        "accepted_by_name": "Support", "accepted_by_id": 3,
        "accepted_at": NOW.isoformat(), "status": "closed",
    }
    messages = [
        history_message("General", 5, "hello", NOW),
        history_message("Support", 3, "", NOW, attachments=[
            SimpleNamespace(filename="shot.png", url="https://x/shot.png")]),
        SimpleNamespace(author=None, content="ghost", created_at=NOW,
                        attachments=[], embeds=[], stickers=[]),
    ]
    text = build_transcript_text(ticket, messages, TZ,
                                 close_reason="Resolved", truncated=True)
    assert "ticket-0001" in text and "Math" in text
    assert "Close/decline reason: Resolved" in text
    assert "General (5): hello" in text
    assert "[attachment: shot.png https://x/shot.png]" in text
    assert "deleted user" in text and "truncated" in text
    # Dhaka time (UTC+6): 12:00 UTC -> 06:00 PM
    assert "06:00 PM" in format_message_line(messages[0], TZ)


@pytest.mark.asyncio
async def test_transcript_capture_post_and_sensitive_routing(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild()
    _people(guild)
    archive = guild.add_channel("ticket-archive")
    private_archive = guild.add_channel("private-ticket-archive")
    ticket_channel = guild.add_channel("ticket-0001", history_messages=[
        history_message("General", 5, "help please", NOW),
        history_message("Support", 3, "on it", NOW),
    ])
    ticket = await _ticket(db, channel_id=ticket_channel.id)
    assert await cog.capture_transcript(guild, ticket, "Resolved")
    assert await cog.post_transcript(guild, ticket)
    assert len(archive.sent) == 1 and not private_archive.sent
    assert archive.sent[0].file is not None
    row = await db.get_transcript(ticket["ticket_id"])
    assert row["status"] == "posted" and row["message_count"] == 2
    assert "help please" in row["text"]
    # Second post is a no-op (closure retry safety)
    assert await cog.post_transcript(guild, ticket)
    assert len(archive.sent) == 1

    # Sensitive ticket: private archive only, never the general one
    secret_channel = guild.add_channel("ticket-0002", history_messages=[
        history_message("General", 5, "private thing", NOW)])
    secret = await _ticket(db, requester_id=6, category="private_concern",
                           channel_id=secret_channel.id)
    await cog.capture_transcript(guild, secret, "Handled")
    await cog.post_transcript(guild, secret)
    assert len(private_archive.sent) == 1 and len(archive.sent) == 1


@pytest.mark.asyncio
async def test_transcript_missing_archive_nonblocking_and_reexport(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild()
    core, committee, support, hr, general = _people(guild)
    ticket_channel = guild.add_channel("ticket-0001", history_messages=[
        history_message("General", 5, "hi", NOW)])
    ticket = await _ticket(db, channel_id=ticket_channel.id)
    await cog.capture_transcript(guild, ticket, "Done")
    # No archive channel exists: post fails softly, text kept in DB
    assert not await cog.post_transcript(guild, ticket)
    row = await db.get_transcript(ticket["ticket_id"])
    assert row["status"] == "failed" and "hi" in row["text"]
    # Re-export gates: general/committee denied, support allowed
    assert not (await cog.export_transcript(
        general, guild, ticket["ticket_id"]))[0]
    assert not (await cog.export_transcript(
        committee, guild, ticket["ticket_id"]))[0]
    ok, _, file = await cog.export_transcript(
        support, guild, ticket["ticket_id"])
    assert ok and file is not None
    # Once the archive exists, posting succeeds
    archive = guild.add_channel("ticket-archive")
    assert await cog.post_transcript(guild, ticket)
    assert archive.sent

    # Sensitive export: Support denied, HR/Core allowed
    secret = await _ticket(db, requester_id=6, category="private_concern")
    await cog.record_declined(guild, secret, "Not eligible")
    assert not (await cog.export_transcript(
        support, guild, secret["ticket_id"]))[0]
    assert (await cog.export_transcript(hr, guild, secret["ticket_id"]))[0]
    assert (await cog.export_transcript(core, guild, secret["ticket_id"]))[0]


@pytest.mark.asyncio
async def test_declined_record_goes_to_archive(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild()
    _people(guild)
    archive = guild.add_channel("ticket-archive")
    ticket = await _ticket(db)
    await cog.record_declined(guild, ticket, "Duplicate request")
    assert len(archive.sent) == 1
    row = await db.get_transcript(ticket["ticket_id"])
    assert row["kind"] == "declined" and "Duplicate request" in row["text"]
    # No satisfaction prompt for declined requests
    assert await db.get_rating(ticket["ticket_id"]) is None


# -- satisfaction ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_satisfaction_prompt_submit_change_window(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild()
    core, committee, support, hr, general = _people(guild)
    ticket = await _ticket(db)
    assert await cog.prompt_satisfaction(guild, ticket)
    assert len(general.dms) == 1
    # Prompt claim: never DM twice
    assert not await cog.prompt_satisfaction(guild, ticket)
    assert len(general.dms) == 1

    # Only the requester can rate; rating changeable in window
    assert not (await cog.submit_rating(999, ticket["ticket_id"], rating=5))[0]
    assert (await cog.submit_rating(5, ticket["ticket_id"], rating=4))[0]
    assert (await cog.submit_rating(
        5, ticket["ticket_id"], rating=5, comment="Great"))[0]
    row = await db.get_rating(ticket["ticket_id"])
    assert row["rating"] == 5 and row["comment"] == "Great"
    # After the 7-day window: rejected
    later = datetime.now(timezone.utc) + timedelta(days=8)
    assert not (await cog.submit_rating(
        5, ticket["ticket_id"], rating=1, now=later))[0]

    # Closed DMs: prompt claimed, failure logged, no crash/fallback
    shy = guild.add_member(6, "Shy", ["Members"], dm_open=False)
    ticket2 = await _ticket(db, requester_id=6)
    assert not await cog.prompt_satisfaction(guild, ticket2)


@pytest.mark.asyncio
async def test_satisfaction_summary_permissions_and_sensitive_comments(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild()
    core, committee, support, hr, general = _people(guild)
    normal = await _ticket(db)
    secret = await _ticket(db, requester_id=6, category="private_concern")
    guild.add_member(6, "General2", ["Members"])
    for ticket, rating, comment in ((normal, 5, "lovely"),
                                    (secret, 2, "sensitive detail")):
        await cog.prompt_satisfaction(guild, ticket)
        await cog.submit_rating(ticket["requester_id"], ticket["ticket_id"],
                                rating=rating,
                                comment=comment)
    # General/committee cannot view at all
    assert not (await cog.satisfaction_text(general, guild))[0]
    assert not (await cog.satisfaction_text(committee, guild))[0]
    # Support sees aggregate + normal comment, sensitive comment hidden
    ok, text = await cog.satisfaction_text(support, guild)
    assert ok and "3.50" in text and "lovely" in text
    assert "sensitive detail" not in text and "hidden" in text
    # HR sees everything
    ok, text = await cog.satisfaction_text(hr, guild)
    assert ok and "sensitive detail" in text
    assert satisfaction_summary_text([], True) == \
        "No satisfaction ratings yet."


# -- escalation -----------------------------------------------------------------

def _ticket_row(**overrides):
    row = {
        "ticket_id": "ticket-0001", "guild_id": 777, "requester_id": 5,
        "category_key": "study_help", "category_name": "Study Help",
        "subject": "Help", "status": "pending_review",
        "created_at": (NOW - timedelta(hours=13)).isoformat(),
        "accepted_at": None, "last_staff_reply_at": None,
        "last_requester_message_at": None, "review_channel_id": None,
    }
    row.update(overrides)
    return row


def test_escalation_due_levels_and_staff_reply_reset():
    # Pending 13h -> level 1; 37h -> level 2 (12 + 24)
    due = escalation_due(_ticket_row(), NOW, 12, 24)
    assert due[0] == "pending_review" and due[2] == 1
    old = _ticket_row(created_at=(NOW - timedelta(hours=37)).isoformat())
    assert escalation_due(old, NOW, 12, 24)[2] == 2
    young = _ticket_row(created_at=(NOW - timedelta(hours=2)).isoformat())
    assert escalation_due(young, NOW, 12, 24) is None

    # Open, no staff reply since accept 13h ago -> due
    open_row = _ticket_row(
        status="open",
        accepted_at=(NOW - timedelta(hours=13)).isoformat())
    assert escalation_due(open_row, NOW, 12, 24)[0] == "awaiting_staff"
    # Staff replied last -> answered, not due
    answered = _ticket_row(
        status="open",
        accepted_at=(NOW - timedelta(hours=30)).isoformat(),
        last_staff_reply_at=(NOW - timedelta(hours=1)).isoformat(),
        last_requester_message_at=(NOW - timedelta(hours=20)).isoformat())
    assert escalation_due(answered, NOW, 12, 24) is None
    # Requester replied after staff 13h ago -> new wait cycle, due
    followup = _ticket_row(
        status="open",
        accepted_at=(NOW - timedelta(hours=40)).isoformat(),
        last_staff_reply_at=(NOW - timedelta(hours=20)).isoformat(),
        last_requester_message_at=(NOW - timedelta(hours=13)).isoformat())
    due = escalation_due(followup, NOW, 12, 24)
    assert due is not None and due[2] == 1
    # Closed tickets never escalate
    assert escalation_due(_ticket_row(status="closed"), NOW, 12, 24) is None


@pytest.mark.asyncio
async def test_escalation_worker_pings_once_and_routes_sensitive(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild()
    _people(guild)
    review = guild.add_channel("support-review")
    private_review = guild.add_channel("private-review")
    cog.bot.get_guild = lambda guild_id: guild

    ticket = await _ticket(db, review_channel_id=review.id)
    # Age it past the 12h threshold
    old = (datetime.now(timezone.utc) - timedelta(hours=13)).isoformat()
    await db._ops_update(
        "UPDATE tickets SET created_at=? WHERE ticket_id=?",
        (old, ticket["ticket_id"]))
    assert await cog.run_escalations() == 1
    assert len(review.sent) == 1
    assert "Escalation" in review.sent[0].content
    assert "<@&" in review.sent[0].content  # Support role pinged
    # Claimed: repeat pass sends nothing
    assert await cog.run_escalations() == 0
    assert len(review.sent) == 1

    # Sensitive pending ticket pings HR in the private review channel
    secret = await _ticket(db, requester_id=6, category="private_concern",
                           review_channel_id=private_review.id)
    await db._ops_update(
        "UPDATE tickets SET created_at=? WHERE ticket_id=?",
        (old, secret["ticket_id"]))
    assert await cog.run_escalations() == 1
    assert len(private_review.sent) == 1 and len(review.sent) == 1
    hr_role = guild.role("HR")
    assert hr_role.mention in private_review.sent[0].content


@pytest.mark.asyncio
async def test_staff_reply_tracking(tmp_path):
    cog, db = await _cog(tmp_path)
    ticket = await _ticket(db)
    await db.record_ticket_message(ticket["ticket_id"], is_staff=True,
                                   timestamp="2026-12-16T01:00:00+00:00")
    await db.record_ticket_message(ticket["ticket_id"], is_staff=True,
                                   timestamp="2026-12-16T02:00:00+00:00")
    await db.record_ticket_message(ticket["ticket_id"], is_requester=True,
                                   timestamp="2026-12-16T03:00:00+00:00")
    row = await db.get_ticket(ticket["ticket_id"])
    assert row["first_staff_reply_at"] == "2026-12-16T01:00:00+00:00"
    assert row["last_staff_reply_at"] == "2026-12-16T02:00:00+00:00"
    assert row["last_requester_message_at"] == "2026-12-16T03:00:00+00:00"


# -- dashboard --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_dashboard_aggregation_and_budget_gating(tmp_path):
    cog, db = await _cog(tmp_path)
    guild = FakeGuild()
    core, committee, support, hr, general = _people(guild)
    now = datetime.now(timezone.utc)

    # Members: one recent with interests, one old + inactive
    await db.upsert_member_profile(
        guild.id, 5, "General",
        joined_at=(now - timedelta(days=2)).isoformat())
    await db.set_member_interests(guild.id, 5, ["App Dev", "AI/ML"])
    await db.upsert_member_profile(
        guild.id, 9, "Ghost",
        joined_at=(now - timedelta(days=200)).isoformat())

    # Event with RSVP, check-in, feedback
    event_id = await db.create_event(
        guild.id, 2, "Committee", "Workshop", "Desc",
        (now - timedelta(days=1)).isoformat(), "Room 1")
    await db.set_event_times(
        event_id, (now - timedelta(days=1)).isoformat(), None)
    await db.set_rsvp(event_id, 5, "General", "going", guild_id=guild.id)
    await db._ops_insert(
        "INSERT INTO event_attendance (event_id,user_id,user_name,method,"
        "checked_in_at) VALUES (?,?,?,?,?)",
        (event_id, 5, "General", "button", now.isoformat()))
    await db.upsert_event_feedback(event_id, 5, "General", rating=5)

    # Tickets: one open, one closed with rating + first response
    await _ticket(db, requester_id=5)
    closed = await _ticket(db, requester_id=6)
    guild.add_member(6, "General2", ["Members"])
    await db.record_ticket_message(
        closed["ticket_id"], is_staff=True,
        timestamp=(now - timedelta(hours=1)).isoformat())
    await db._ops_update(
        "UPDATE tickets SET status='closed', closed_at=? WHERE ticket_id=?",
        (now.isoformat(), closed["ticket_id"]))
    await cog.prompt_satisfaction(guild, closed)
    await cog.submit_rating(6, closed["ticket_id"], rating=4)

    # Task overdue + budget balance
    await db.create_task(guild.id, "Poster", 2, 1,
                         deadline=(now - timedelta(days=1)).isoformat())
    await db.add_budget_entry(guild.id, "income", 100000, "Sponsorship",
                              "", now.date().isoformat(), 1, "Core")
    await db.add_budget_entry(guild.id, "expense", 25050, "Food",
                              "", now.date().isoformat(), 1, "Core")

    data = await db.get_dashboard_data(guild.id)
    assert data["members_total"] == 2 and data["joined_30d"] == 1
    assert data["interest_counts"] == {"App Dev": 1, "AI/ML": 1}
    assert data["tickets_open"] == 0 and data["tickets_pending"] == 1
    assert data["tickets_closed_30d"] == 1
    assert data["satisfaction_avg"] == 4.0
    assert data["tasks_open"] == 1 and data["tasks_overdue"] == 1
    assert data["budget_balance_paisa"] == 74950
    assert [m["user_id"] for m in data["inactive_members"]] == [9]
    assert data["recent_events"][0]["going"] == 1
    assert data["recent_events"][0]["attended"] == 1

    # Plain Committee: dashboard yes, budget section hidden
    ok, embed, _ = await cog.dashboard_embed(committee, guild)
    assert ok and embed is not None
    field_names = [f.name for f in embed.fields]
    assert not any("Budget" in n for n in field_names)
    # Core: budget visible
    ok, embed, _ = await cog.dashboard_embed(core, guild)
    assert ok and any("Budget" in f.name for f in embed.fields)
    assert any("749.50" in f.value for f in embed.fields)
    # General member: denied
    assert not (await cog.dashboard_embed(general, guild))[0]
    # Pure builder also respects the flag
    plain = build_dashboard_embed(data, include_budget=False, color=1,
                                  inactive_days=60)
    assert not any("Budget" in f.name for f in plain.fields)


@pytest.mark.asyncio
async def test_retention_purges_old_archive(tmp_path):
    config = AppConfig(discord_token="test-token")
    config.support.transcript_retention_days = 30
    cog, db = await _cog(tmp_path, config)
    guild = FakeGuild()
    _people(guild)
    archive = guild.add_channel("ticket-archive")
    cog.bot.get_guild = lambda guild_id: guild
    ticket = await _ticket(db)
    await db.upsert_transcript(ticket["ticket_id"], guild.id, False,
                               "closed", "secret text", 1)
    assert await cog.post_transcript(guild, ticket)
    message = archive.sent[0]
    old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    await db._ops_update(
        "UPDATE ticket_transcripts SET posted_at=? WHERE ticket_id=?",
        (old, ticket["ticket_id"]))
    assert await cog.run_retention() == 1
    assert message.deleted
    row = await db.get_transcript(ticket["ticket_id"])
    assert row["status"] == "purged" and row["text"] == ""
