"""Regression tests for the 2026-12-16 audit fixes.

Covers: multi-guild ticket ID uniqueness + counter migration, atomic
one-ticket-per-member enforcement (and the config flag), cross-guild event
rejection at the DB layer, sensitive-category Sheets routing, Sheets RAW
input + queue lock, reminder duration cap, and closure retry.
"""

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from clubhub.config import AppConfig, SheetsConfig, TicketCategoryConfig
from clubhub.cogs.community_cog import parse_duration_to_seconds
from clubhub.cogs.ticket_cog import TicketCog
from clubhub.database import DatabaseManager
from clubhub.services.sheets import GoogleSheetsService


async def make_db(tmp_path, name="t.db", **kwargs):
    manager = DatabaseManager(str(tmp_path / name), **kwargs)
    await manager.connect()
    return manager


async def make_ticket(db, ticket_id, guild_id, user_id, category_key="general"):
    return await db.create_ticket(
        ticket_id=ticket_id,
        guild_id=guild_id,
        requester_id=user_id,
        requester_name="User",
        category_key=category_key,
        category_name="General",
        subject="s",
        description="d",
    )


# --------------------------------------------------------------------------
# 2. Multi-guild ticket IDs
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ticket_ids_unique_across_guilds(tmp_path):
    db = await make_db(tmp_path)
    try:
        id_a = await db.get_next_ticket_id(guild_id=111, prefix="ticket")
        id_b = await db.get_next_ticket_id(guild_id=222, prefix="ticket")
        assert id_a != id_b
        # Both rows insert cleanly (previously the second collided on the PK)
        await make_ticket(db, id_a, guild_id=111, user_id=1)
        await make_ticket(db, id_b, guild_id=222, user_id=1)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_global_counter_seeded_above_existing_tickets(tmp_path):
    """Upgrading an old DB must never reissue an existing ticket number."""
    db = await make_db(tmp_path)
    await make_ticket(db, "ticket-0042", guild_id=111, user_id=1)
    await db.close()

    db = await make_db(tmp_path)  # reopen: migration runs again
    try:
        next_id = await db.get_next_ticket_id(guild_id=999, prefix="ticket")
        assert next_id == "ticket-0043"
    finally:
        await db.close()


# --------------------------------------------------------------------------
# 3. One ticket per member, atomically + config flag
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_one_ticket_per_member_enforced_by_index(tmp_path):
    db = await make_db(tmp_path)
    try:
        await make_ticket(db, "ticket-0001", guild_id=111, user_id=7)
        with pytest.raises(sqlite3.IntegrityError):
            await make_ticket(db, "ticket-0002", guild_id=111, user_id=7)
        # Same member in another guild, and another member here, are fine
        await make_ticket(db, "ticket-0003", guild_id=222, user_id=7)
        await make_ticket(db, "ticket-0004", guild_id=111, user_id=8)
        # After closure the member may submit again
        await db.mark_ticket_closed("ticket-0001")
        await make_ticket(db, "ticket-0005", guild_id=111, user_id=7)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_one_ticket_flag_off_allows_multiple(tmp_path):
    db = await make_db(tmp_path, one_ticket_per_member=False)
    try:
        await make_ticket(db, "ticket-0001", guild_id=111, user_id=7)
        await make_ticket(db, "ticket-0002", guild_id=111, user_id=7)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_existing_duplicates_do_not_crash_startup(tmp_path):
    db = await make_db(tmp_path, one_ticket_per_member=False)
    await make_ticket(db, "ticket-0001", guild_id=111, user_id=7)
    await make_ticket(db, "ticket-0002", guild_id=111, user_id=7)
    await db.close()

    # Index cannot be built over duplicates; connect must still succeed
    db = await make_db(tmp_path, one_ticket_per_member=True)
    try:
        assert await db.has_active_or_pending_ticket(111, 7)
    finally:
        await db.close()


# --------------------------------------------------------------------------
# 4. Cross-guild event access
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cross_guild_event_rejected(tmp_path):
    db = await make_db(tmp_path)
    try:
        event_id = await db.create_event(
            guild_id=111, organizer_id=1, organizer_name="Org",
            title="Workshop", description="d", event_time="t", location="l",
        )
        assert await db.get_event_for_guild(event_id, 111) is not None
        assert await db.get_event_for_guild(event_id, 222) is None

        # Mutations from another guild are no-ops
        assert await db.publish_event(event_id, 1, 2, guild_id=222) is False
        assert await db.cancel_event(event_id, guild_id=222) is False
        assert await db.conclude_event(event_id, guild_id=222) is False
        assert await db.delete_event(event_id, guild_id=222) is False
        assert (await db.get_event(event_id))["status"] == "draft"

        # RSVP / question from another guild rejected
        assert await db.set_rsvp(event_id, 5, "Eve", "going", guild_id=222) is False
        assert await db.add_event_question(event_id, 5, "Eve", "?", guild_id=222) is None

        # Same-guild paths still work
        assert await db.set_rsvp(event_id, 5, "Eve", "going", guild_id=111) is True
        q_id = await db.add_event_question(event_id, 5, "Eve", "?", guild_id=111)
        assert q_id is not None
        assert await db.review_event_question(q_id, "answered", 9, guild_id=222) is False
        assert await db.review_event_question(q_id, "answered", 9, guild_id=111) is True
        assert await db.publish_event(event_id, 1, 2, guild_id=111) is True
    finally:
        await db.close()


# --------------------------------------------------------------------------
# 6. Sensitive routing + Sheets RAW / lock
# --------------------------------------------------------------------------

def bare_ticket_cog():
    cog = object.__new__(TicketCog)
    cog.config = AppConfig(discord_token="test")
    cog.config.tickets.categories = {
        "general": TicketCategoryConfig(
            key="general", display_name="General", description="",
            review_channel="support-review", handling_roles=[], is_sensitive=False,
        ),
        "hr_case": TicketCategoryConfig(
            key="hr_case", display_name="HR Case", description="",
            review_channel="private-review", handling_roles=[], is_sensitive=True,
        ),
    }
    return cog


def test_sensitive_flag_comes_from_category_config():
    cog = bare_ticket_cog()
    # Custom sensitive category (not the old hardcoded "private_concern")
    assert cog._is_sensitive({"category_key": "hr_case"}) is True
    assert cog._is_sensitive({"category_key": "general"}) is False
    assert cog._is_sensitive({"category_key": "private_concern"}) is False
    assert cog._is_sensitive({"category_key": "missing"}) is False


@pytest.mark.asyncio
async def test_sheets_raw_input_and_queue_lock(tmp_path):
    db = await make_db(tmp_path)
    try:
        cfg = SheetsConfig(enabled=True, spreadsheet_id="sheet-1")
        svc = GoogleSheetsService(config=cfg, db=db)

        append_calls = []

        def fake_append(**kwargs):
            append_calls.append(kwargs)
            return SimpleNamespace(execute=lambda: {"ok": True})

        svc._service = SimpleNamespace(
            spreadsheets=lambda: SimpleNamespace(
                values=lambda: SimpleNamespace(append=fake_append)
            )
        )
        svc._initialized = True

        await db.enqueue_sheet_record(
            "ticket-0001",
            {"ticket_id": "ticket-0001", "subject": "=HYPERLINK(evil)",
             "is_sensitive": True},
        )
        # Concurrent processors must not double-append the same row
        await asyncio.gather(svc.process_queue(), svc.process_queue())

        assert len(append_calls) == 1
        assert append_calls[0]["valueInputOption"] == "RAW"
        assert append_calls[0]["range"].startswith(cfg.sensitive_worksheet)
    finally:
        await db.close()


# --------------------------------------------------------------------------
# 5. Closure stays 'closing' on delete failure, watchdog retry succeeds
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_closure_retry_after_delete_failure(tmp_path):
    db = await make_db(tmp_path)
    try:
        await make_ticket(db, "ticket-0001", guild_id=111, user_id=7)
        await db.accept_ticket_atomic(
            "ticket-0001", accepted_by_id=9, accepted_by_name="Staff",
            discord_text_channel_id=555,
        )

        channel = MagicMock()
        channel.id = 555
        channel.delete = AsyncMock(side_effect=RuntimeError("discord 500"))
        guild = MagicMock()
        guild.get_channel = lambda cid: channel if cid == 555 else None
        guild.get_member = lambda uid: None

        cog = bare_ticket_cog()
        cog.db = db
        cog.bot = SimpleNamespace(get_guild=lambda gid: guild)
        cog.sheets = SimpleNamespace(record_ticket_event=AsyncMock())
        cog._resolve_channel = lambda g, ref: None

        ok = await cog.execute_ticket_closure("ticket-0001", None, "done")
        assert ok is False
        assert (await db.get_ticket("ticket-0001"))["status"] == "closing"
        cog.sheets.record_ticket_event.assert_not_called()

        channel.delete = AsyncMock(return_value=None)
        ok = await cog.execute_ticket_closure("ticket-0001", None, "done")
        assert ok is True
        assert (await db.get_ticket("ticket-0001"))["status"] == "closed"
        cog.sheets.record_ticket_event.assert_called_once()
    finally:
        await db.close()


# --------------------------------------------------------------------------
# 7. Reminder duration cap
# --------------------------------------------------------------------------

def test_reminder_duration_cap():
    assert parse_duration_to_seconds("30m") == 1800
    assert parse_duration_to_seconds("365d") == 365 * 86400
    assert parse_duration_to_seconds("366d") is None
    assert parse_duration_to_seconds("999999d") is None
    assert parse_duration_to_seconds("0m") is None
    assert parse_duration_to_seconds("banana") is None
