"""SQLite Database manager and data access layer for ClubHub."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import aiosqlite

logger = logging.getLogger("clubhub.database")

# ticket_counters row with this guild_id holds the single global counter.
# Ticket IDs (ticket-0001, ...) are the tickets PRIMARY KEY, so the sequence
# must be global: a per-guild counter makes a second guild's first ticket
# collide with the first guild's. Numbers are therefore unique across
# guilds but no longer gapless within one guild.
GLOBAL_TICKET_COUNTER_GUILD_ID = 0


class DatabaseManager:
    """Manages SQLite operations asynchronously using aiosqlite."""

    def __init__(self, db_path: str = "clubhub.db", one_ticket_per_member: bool = True):
        self.db_path = db_path
        self.one_ticket_per_member = one_ticket_per_member
        self._connection: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        """Establish database connection and initialize tables."""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._connection = await aiosqlite.connect(self.db_path)
        self._connection.row_factory = aiosqlite.Row
        await self._init_schema()

    async def close(self) -> None:
        """Close the database connection."""
        if self._connection:
            await self._connection.close()
            self._connection = None

    async def _init_schema(self) -> None:
        """Create necessary tables if they do not exist."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            # Tickets Table
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    requester_id INTEGER NOT NULL,
                    requester_name TEXT NOT NULL,
                    category_key TEXT NOT NULL,
                    category_name TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    description TEXT NOT NULL,
                    status TEXT NOT NULL,
                    handling_role_id INTEGER,
                    review_message_id INTEGER,
                    review_channel_id INTEGER,
                    accepted_by_id INTEGER,
                    accepted_by_name TEXT,
                    accepted_at TEXT,
                    created_at TEXT NOT NULL,
                    closed_at TEXT,
                    closed_by_id INTEGER,
                    outcome_reason TEXT,
                    discord_category_id INTEGER,
                    discord_text_channel_id INTEGER,
                    discord_voice_channel_id INTEGER,
                    control_message_id INTEGER,
                    last_activity_at TEXT NOT NULL,
                    warned_at TEXT
                )
                """
            )
            await cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_tickets_guild_requester ON tickets(guild_id, requester_id, status)"
            )
            await cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status)"
            )
            await cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_tickets_text_ch ON tickets(discord_text_channel_id)"
            )

            # Ticket Counter per Guild (for formatted TICKET-0001 IDs)
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS ticket_counters (
                    guild_id INTEGER PRIMARY KEY,
                    last_ticket_number INTEGER NOT NULL DEFAULT 0
                )
                """
            )

            # Events Table
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    organizer_id INTEGER NOT NULL,
                    organizer_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    event_time TEXT NOT NULL,
                    location TEXT NOT NULL,
                    audience TEXT NOT NULL DEFAULT 'public',
                    status TEXT NOT NULL DEFAULT 'draft',
                    channel_id INTEGER,
                    message_id INTEGER,
                    created_at TEXT NOT NULL
                )
                """
            )

            # Event RSVPs Table
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS event_rsvps (
                    event_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    response TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (event_id, user_id),
                    FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE CASCADE
                )
                """
            )

            # Event Questions Table (Moderated Q&A Queue)
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS event_questions (
                    question_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    question TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    reviewed_by_id INTEGER,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (event_id) REFERENCES events(event_id) ON DELETE CASCADE
                )
                """
            )

            # Reminders Table
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS reminders (
                    reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    remind_at TEXT NOT NULL,
                    message TEXT NOT NULL,
                    is_activity INTEGER NOT NULL DEFAULT 0,
                    delivered INTEGER NOT NULL DEFAULT 0
                )
                """
            )

            # Google Sheets Offline Retry Queue
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS sheets_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    last_error TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )

            # Anti-spam offense history (Phase 1). Counts decay by age at
            # read time; rows are kept for the recent-offenses listing.
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS spam_offenses (
                    offense_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            await cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_spam_offenses_user "
                "ON spam_offenses(guild_id, user_id, created_at)"
            )
            # Ban-button alerts: maps the bot-log message to its target so
            # the persistent button still works after a restart.
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS spam_ban_alerts (
                    message_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    resolved_by_id INTEGER,
                    resolved_at TEXT
                )
                """
            )

            # Onboarding profiles + interests (Phase 2). Birthday is
            # month/day only and opt-in (birthday_share); joined_at drives
            # join-anniversary announcements and recent-joiner analytics.
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS member_profiles (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL DEFAULT '',
                    joined_at TEXT,
                    birthday_month INTEGER,
                    birthday_day INTEGER,
                    birthday_share INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                )
                """
            )
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS member_interests (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    interest TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (guild_id, user_id, interest)
                )
                """
            )
            await cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_member_interests_interest "
                "ON member_interests(guild_id, interest)"
            )
            # One celebration announcement per member/kind/year, so the
            # hourly check + restarts never double-post.
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS celebration_log (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    announced_at TEXT NOT NULL,
                    PRIMARY KEY (guild_id, user_id, kind, year)
                )
                """
            )

            # Phase 3 events-complete tables. Reminder/feedback rows are
            # claimed in the DB before any DM is sent, so restarts and
            # overlapping worker passes never double-send.
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS event_reminder_log (
                    event_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    lead_minutes INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'claimed',
                    claimed_at TEXT NOT NULL,
                    PRIMARY KEY (event_id, user_id, lead_minutes)
                )
                """
            )
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS event_attendance (
                    event_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    method TEXT NOT NULL,
                    late INTEGER NOT NULL DEFAULT 0,
                    checked_in_at TEXT NOT NULL,
                    PRIMARY KEY (event_id, user_id)
                )
                """
            )
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS event_feedback (
                    event_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL,
                    rating INTEGER,
                    comment TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (event_id, user_id)
                )
                """
            )
            await cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS event_feedback_prompts (
                    event_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    prompted_at TEXT NOT NULL,
                    reminded_at TEXT,
                    PRIMARY KEY (event_id, user_id)
                )
                """
            )


            # Phase 4 club operations tables. All guild-scoped. Scheduled
            # sends (nudges/reminders) are DB-claimed before sending so
            # restarts/overlapping workers never double-send. Election /
            # anonymous-poll ballots store NO user_id: voter_key is an
            # HMAC keyed by the bot token (see operations_cog), and
            # participation (turnout) lives in a separate table.
            for _ddl in (
                """CREATE TABLE IF NOT EXISTS meetings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL, title TEXT NOT NULL,
                    agenda TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    decisions TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    created_by_id INTEGER NOT NULL,
                    created_by_name TEXT NOT NULL DEFAULT '',
                    channel_id INTEGER, message_id INTEGER,
                    minutes_channel_id INTEGER, minutes_message_id INTEGER,
                    started_at TEXT NOT NULL, ended_at TEXT)""",
                """CREATE TABLE IF NOT EXISTS meeting_attendance (
                    meeting_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL DEFAULT '',
                    checked_in_at TEXT NOT NULL,
                    PRIMARY KEY (meeting_id, user_id))""",
                """CREATE TABLE IF NOT EXISTS club_tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL, title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    assignee_id INTEGER NOT NULL,
                    assignee_name TEXT NOT NULL DEFAULT '',
                    created_by_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'todo',
                    deadline TEXT, meeting_id INTEGER,
                    message_id INTEGER,
                    last_nudge_date TEXT,
                    created_at TEXT NOT NULL, completed_at TEXT,
                    completed_by_id INTEGER)""",
                """CREATE TABLE IF NOT EXISTS polls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'poll',
                    question TEXT NOT NULL, options_json TEXT NOT NULL,
                    multi_choice INTEGER NOT NULL DEFAULT 0,
                    hide_results INTEGER NOT NULL DEFAULT 1,
                    allow_vote_change INTEGER NOT NULL DEFAULT 1,
                    eligible_role TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_by_id INTEGER NOT NULL,
                    channel_id INTEGER, message_id INTEGER,
                    closes_at TEXT, created_at TEXT NOT NULL,
                    closed_at TEXT, close_claimed INTEGER NOT NULL DEFAULT 0)""",
                """CREATE TABLE IF NOT EXISTS poll_voters (
                    poll_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                    voted_at TEXT NOT NULL,
                    PRIMARY KEY (poll_id, user_id))""",
                """CREATE TABLE IF NOT EXISTS poll_ballots (
                    poll_id INTEGER NOT NULL, voter_key TEXT NOT NULL,
                    choices_json TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY (poll_id, voter_key))""",
                """CREATE TABLE IF NOT EXISTS announcements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL, title TEXT NOT NULL,
                    body TEXT NOT NULL, target_channel TEXT NOT NULL,
                    mention_everyone INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    drafter_id INTEGER NOT NULL,
                    drafter_name TEXT NOT NULL DEFAULT '',
                    decided_by_id INTEGER, decision_reason TEXT,
                    approval_channel_id INTEGER, approval_message_id INTEGER,
                    posted_channel_id INTEGER, posted_message_id INTEGER,
                    created_at TEXT NOT NULL, decided_at TEXT)""",
                """CREATE TABLE IF NOT EXISTS budget_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL, kind TEXT NOT NULL,
                    amount_paisa INTEGER NOT NULL,
                    category TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
                    entry_date TEXT NOT NULL,
                    created_by_id INTEGER NOT NULL,
                    created_by_name TEXT NOT NULL DEFAULT '',
                    voided_by_id INTEGER, void_reason TEXT,
                    created_at TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS bookable_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL, name TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'equipment',
                    description TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_by_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS bookings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL, item_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_name TEXT NOT NULL DEFAULT '',
                    start_at TEXT NOT NULL, end_at TEXT NOT NULL,
                    purpose TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    reminder_claimed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS resources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL, title TEXT NOT NULL,
                    url TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'General',
                    description TEXT NOT NULL DEFAULT '',
                    added_by_id INTEGER NOT NULL,
                    added_by_name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL)""",
            ):
                await cursor.execute(_ddl)

            # Phase 5 support tables: transcripts (text kept in DB so a
            # missing archive channel never loses it and !transcript can
            # re-export), satisfaction ratings (one per ticket; the row
            # doubles as the DM-prompt claim), escalation claims (one
            # ping per ticket/kind/wait-cycle/level, restart-safe).
            for _ddl in (
                """CREATE TABLE IF NOT EXISTS ticket_transcripts (
                    ticket_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    sensitive INTEGER NOT NULL DEFAULT 0,
                    kind TEXT NOT NULL DEFAULT 'closed',
                    status TEXT NOT NULL DEFAULT 'captured',
                    text TEXT NOT NULL DEFAULT '',
                    message_count INTEGER NOT NULL DEFAULT 0,
                    archive_channel_id INTEGER,
                    archive_message_id INTEGER,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    posted_at TEXT)""",
                """CREATE TABLE IF NOT EXISTS ticket_ratings (
                    ticket_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    requester_id INTEGER NOT NULL,
                    sensitive INTEGER NOT NULL DEFAULT 0,
                    rating INTEGER, comment TEXT,
                    prompted_at TEXT NOT NULL,
                    created_at TEXT, updated_at TEXT)""",
                """CREATE TABLE IF NOT EXISTS ticket_escalations (
                    ticket_id TEXT NOT NULL, kind TEXT NOT NULL,
                    anchor_at TEXT NOT NULL, level INTEGER NOT NULL,
                    claimed_at TEXT NOT NULL,
                    PRIMARY KEY (ticket_id, kind, anchor_at, level))""",
            ):
                await cursor.execute(_ddl)

            await self._migrate(cursor)

        await self._connection.commit()

    async def _migrate(self, cursor: aiosqlite.Cursor) -> None:
        """Idempotent migrations for databases created by older versions."""
        # 1. Seed the global ticket counter above every number already used,
        #    so upgraded DBs never reissue an existing ticket_id.
        await cursor.execute("SELECT ticket_id FROM tickets")
        max_used = 0
        for (ticket_id,) in await cursor.fetchall():
            match = re.search(r"(\d+)$", str(ticket_id))
            if match:
                max_used = max(max_used, int(match.group(1)))
        await cursor.execute(
            "SELECT COALESCE(MAX(last_ticket_number), 0) FROM ticket_counters"
        )
        row = await cursor.fetchone()
        max_used = max(max_used, int(row[0]) if row else 0)
        await cursor.execute(
            """
            INSERT INTO ticket_counters (guild_id, last_ticket_number)
            VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                last_ticket_number = MAX(last_ticket_number, excluded.last_ticket_number)
            """,
            (GLOBAL_TICKET_COUNTER_GUILD_ID, max_used),
        )

        # 2. One active/pending ticket per member, enforced by the DB itself
        #    (the check-then-insert in the cog is racy). If an old DB already
        #    contains duplicates the index cannot be built; log and continue
        #    rather than crash startup — enforcement then falls back to the
        #    cog-level check until the duplicates are resolved.
        if self.one_ticket_per_member:
            try:
                await cursor.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_one_active_per_member
                    ON tickets(guild_id, requester_id)
                    WHERE status IN ('pending_review', 'open', 'closing')
                    """
                )
            except sqlite3.IntegrityError:
                logger.warning(
                    "Could not create one-ticket-per-member unique index: "
                    "existing duplicate active tickets. Resolve them and restart "
                    "to enable atomic enforcement."
                )
        else:
            await cursor.execute(
                "DROP INDEX IF EXISTS idx_tickets_one_active_per_member"
            )

        # 2b. Phase 3 event columns (machine-readable times, native
        #     Scheduled Event mirror id, check-in state, feedback prompt).
        await cursor.execute("PRAGMA table_info(events)")
        event_columns = {r[1] for r in await cursor.fetchall()}
        for column, ddl in (
            ("starts_at", "TEXT"),
            ("ends_at", "TEXT"),
            ("scheduled_event_id", "INTEGER"),
            ("checkin_code", "TEXT"),
            ("checkin_opened_at", "TEXT"),
            ("checkin_closed_at", "TEXT"),
            ("feedback_prompted_at", "TEXT"),
        ):
            if column not in event_columns:
                await cursor.execute(
                    f"ALTER TABLE events ADD COLUMN {column} {ddl}"
                )
        # Backfill starts_at from the Discord timestamp embedded in the
        # display string ("<t:unix:F> ...") for pre-Phase-3 events.
        await cursor.execute(
            "SELECT event_id, event_time FROM events WHERE starts_at IS NULL"
        )
        for event_id, event_time in await cursor.fetchall():
            match = re.search(r"<t:(\d+)(?::[A-Za-z])?>", str(event_time or ""))
            if match:
                starts = datetime.fromtimestamp(
                    int(match.group(1)), tz=timezone.utc
                ).isoformat()
                await cursor.execute(
                    "UPDATE events SET starts_at = ? WHERE event_id = ?",
                    (starts, event_id),
                )

        # 2c. Phase 5 ticket reply tracking (escalation + first-response
        #     stats). Staff = authorized handler who is not the requester.
        await cursor.execute("PRAGMA table_info(tickets)")
        ticket_columns = {r[1] for r in await cursor.fetchall()}
        for column in ("first_staff_reply_at", "last_staff_reply_at",
                       "last_requester_message_at"):
            if column not in ticket_columns:
                await cursor.execute(
                    f"ALTER TABLE tickets ADD COLUMN {column} TEXT"
                )

        # 3. Reminder delivery attempts (bounded retry instead of silent loss).
        await cursor.execute("PRAGMA table_info(reminders)")
        columns = {r[1] for r in await cursor.fetchall()}
        if "attempts" not in columns:
            await cursor.execute(
                "ALTER TABLE reminders ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )

    # =========================================================================
    # Ticket Operations
    # =========================================================================

    async def get_next_ticket_id(self, guild_id: int, prefix: str = "TICKET") -> str:
        """Generate the next ticket identifier.

        The sequence is global (guild_id kept for API compatibility): ticket
        IDs are the tickets PRIMARY KEY, so per-guild sequences collide when
        the bot serves more than one guild.
        """
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO ticket_counters (guild_id, last_ticket_number)
                VALUES (?, 1)
                ON CONFLICT(guild_id) DO UPDATE SET
                    last_ticket_number = last_ticket_number + 1
                RETURNING last_ticket_number
                """,
                (GLOBAL_TICKET_COUNTER_GUILD_ID,),
            )
            row = await cursor.fetchone()
            num = row[0] if row else 1
            await self._connection.commit()
            return f"{prefix}-{num:04d}"

    async def has_active_or_pending_ticket(self, guild_id: int, requester_id: int) -> bool:
        """Check if a member has a pending or active ticket on the server.
        
        Per Section 9.3:
        Existing status:
        - Pending review: No other request allowed
        - Open: No other request allowed
        - Closing: No other request allowed
        - Closed: Yes (allowed)
        - Declined: Yes (allowed)
        """
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT 1 FROM tickets
                WHERE guild_id = ? AND requester_id = ? AND status IN ('pending_review', 'open', 'closing')
                LIMIT 1
                """,
                (guild_id, requester_id),
            )
            row = await cursor.fetchone()
            return row is not None

    async def create_ticket(
        self,
        ticket_id: str,
        guild_id: int,
        requester_id: int,
        requester_name: str,
        category_key: str,
        category_name: str,
        subject: str,
        description: str,
        review_channel_id: Optional[int] = None,
        review_message_id: Optional[int] = None,
        handling_role_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Record a newly submitted ticket in 'pending_review' status."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO tickets (
                    ticket_id, guild_id, requester_id, requester_name,
                    category_key, category_name, subject, description,
                    status, review_channel_id, review_message_id, handling_role_id,
                    created_at, last_activity_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, ?, ?, ?, ?)
                """,
                (
                    ticket_id,
                    guild_id,
                    requester_id,
                    requester_name,
                    category_key,
                    category_name,
                    subject,
                    description,
                    review_channel_id,
                    review_message_id,
                    handling_role_id,
                    now_iso,
                    now_iso,
                ),
            )
            await self._connection.commit()

        ticket = await self.get_ticket(ticket_id)
        assert ticket is not None
        return ticket

    async def set_ticket_review_message(
        self, ticket_id: str, review_channel_id: int, review_message_id: int
    ) -> None:
        """Attach the posted review-queue message to a ticket row.

        Submission inserts the row first (so the one-ticket index arbitrates
        races) and posts the review card second; this links the two.
        """
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE tickets SET review_channel_id = ?, review_message_id = ? WHERE ticket_id = ?",
                (review_channel_id, review_message_id, ticket_id),
            )
            await self._connection.commit()

    async def delete_ticket(self, ticket_id: str) -> None:
        """Remove a ticket row entirely (submission rollback only)."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute("DELETE FROM tickets WHERE ticket_id = ?", (ticket_id,))
            await self._connection.commit()

    async def get_ticket(self, ticket_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a ticket record by its ticket_id."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute("SELECT * FROM tickets WHERE ticket_id = ? COLLATE NOCASE", (ticket_id,))
            row = await cursor.fetchone()
            if row:
                return dict(row)
            return None

    async def get_ticket_by_text_channel(self, channel_id: int) -> Optional[Dict[str, Any]]:
        """Fetch a ticket record by its active Discord text channel ID."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM tickets WHERE discord_text_channel_id = ? AND status IN ('open', 'closing')",
                (channel_id,),
            )
            row = await cursor.fetchone()
            if row:
                return dict(row)
            return None

    async def get_ticket_by_review_message(self, message_id: int) -> Optional[Dict[str, Any]]:
        """Fetch a ticket record by its review queue message ID."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM tickets WHERE review_message_id = ?", (message_id,)
            )
            row = await cursor.fetchone()
            if row:
                return dict(row)
            return None

    async def accept_ticket_atomic(
        self,
        ticket_id: str,
        accepted_by_id: int,
        accepted_by_name: str,
        discord_category_id: Optional[int] = None,
        discord_text_channel_id: Optional[int] = None,
        discord_voice_channel_id: Optional[int] = None,
        control_message_id: Optional[int] = None,
    ) -> bool:
        """Atomically transition a ticket from 'pending_review' to 'open'.
        
        Returns True if successful, or False if another staff member already accepted or declined.
        """
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE tickets
                SET status = 'open',
                    accepted_by_id = ?,
                    accepted_by_name = ?,
                    accepted_at = ?,
                    discord_category_id = ?,
                    discord_text_channel_id = ?,
                    discord_voice_channel_id = ?,
                    control_message_id = ?,
                    last_activity_at = ?,
                    warned_at = NULL
                WHERE ticket_id = ? AND status = 'pending_review'
                """,
                (
                    accepted_by_id,
                    accepted_by_name,
                    now_iso,
                    discord_category_id,
                    discord_text_channel_id,
                    discord_voice_channel_id,
                    control_message_id,
                    now_iso,
                    ticket_id,
                ),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def decline_ticket_atomic(
        self,
        ticket_id: str,
        declined_by_id: int,
        reason: str,
    ) -> bool:
        """Atomically decline a pending ticket."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE tickets
                SET status = 'declined',
                    closed_by_id = ?,
                    closed_at = ?,
                    outcome_reason = ?
                WHERE ticket_id = ? AND status = 'pending_review'
                """,
                (declined_by_id, now_iso, reason, ticket_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def update_ticket_activity(self, ticket_id: str, timestamp: Optional[str] = None) -> None:
        """Reset the inactivity timestamp when human activity is detected."""
        assert self._connection is not None
        now_iso = timestamp or datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE tickets
                SET last_activity_at = ?,
                    warned_at = NULL
                WHERE ticket_id = ? AND status = 'open'
                """,
                (now_iso, ticket_id),
            )
            await self._connection.commit()

    async def set_ticket_warned(self, ticket_id: str, timestamp: Optional[str] = None) -> None:
        """Record that an inactivity warning has been posted to this ticket."""
        assert self._connection is not None
        now_iso = timestamp or datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE tickets SET warned_at = ? WHERE ticket_id = ?",
                (now_iso, ticket_id),
            )
            await self._connection.commit()

    async def clear_ticket_warned(self, ticket_id: str) -> None:
        """Clear warning status after a user selects Keep Open."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE tickets SET warned_at = NULL, last_activity_at = ? WHERE ticket_id = ?",
                (now_iso, ticket_id),
            )
            await self._connection.commit()

    async def mark_ticket_closing(self, ticket_id: str, closed_by_id: Optional[int], reason: str) -> bool:
        """Mark ticket status as 'closing' before deleting channels."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE tickets
                SET status = 'closing',
                    closed_by_id = CASE WHEN status = 'closing'
                                        THEN closed_by_id ELSE ? END,
                    outcome_reason = ?,
                    closed_at = ?
                WHERE ticket_id = ? AND status IN ('open', 'closing')
                """,
                (closed_by_id, reason, now_iso, ticket_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def mark_ticket_closed(self, ticket_id: str) -> None:
        """Mark ticket status as 'closed' after channel deletion completes."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE tickets
                SET status = 'closed',
                    closed_at = COALESCE(closed_at, ?)
                WHERE ticket_id = ?
                """,
                (now_iso, ticket_id),
            )
            await self._connection.commit()

    async def get_active_tickets(self, guild_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Retrieve all currently open or closing tickets."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            if guild_id:
                await cursor.execute(
                    "SELECT * FROM tickets WHERE guild_id = ? AND status IN ('open', 'closing')",
                    (guild_id,),
                )
            else:
                await cursor.execute(
                    "SELECT * FROM tickets WHERE status IN ('open', 'closing')"
                )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_pending_tickets(self, guild_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Retrieve all pending review tickets."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            if guild_id:
                await cursor.execute(
                    "SELECT * FROM tickets WHERE guild_id = ? AND status = 'pending_review'",
                    (guild_id,),
                )
            else:
                await cursor.execute(
                    "SELECT * FROM tickets WHERE status = 'pending_review'"
                )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # =========================================================================
    # Events & RSVP Operations
    # =========================================================================

    async def create_event(
        self,
        guild_id: int,
        organizer_id: int,
        organizer_name: str,
        title: str,
        description: str,
        event_time: str,
        location: str,
        audience: str = "public",
        status: str = "draft",
        starts_at: Optional[str] = None,
        ends_at: Optional[str] = None,
    ) -> int:
        """Create a new event record."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO events (
                    guild_id, organizer_id, organizer_name, title, description,
                    event_time, location, audience, status, created_at,
                    starts_at, ends_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    organizer_id,
                    organizer_name,
                    title,
                    description,
                    event_time,
                    location,
                    audience,
                    status,
                    now_iso,
                    starts_at,
                    ends_at,
                ),
            )
            event_id = cursor.lastrowid
            await self._connection.commit()
            assert event_id is not None
            return event_id

    async def get_event(self, event_id: int) -> Optional[Dict[str, Any]]:
        """Fetch an event by event_id (no guild check; prefer get_event_for_guild)."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute("SELECT * FROM events WHERE event_id = ?", (event_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_event_for_guild(
        self, event_id: int, guild_id: int
    ) -> Optional[Dict[str, Any]]:
        """Fetch an event only if it belongs to guild_id.

        Event IDs are sequential across guilds, so every user-facing lookup
        must be guild-scoped or an organizer in one guild can act on
        another guild's events.
        """
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM events WHERE event_id = ? AND guild_id = ?",
                (event_id, guild_id),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def publish_event(self, event_id: int, channel_id: int, message_id: int, guild_id: Optional[int] = None) -> bool:
        """Mark an event as published with its Discord message details."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE events
                SET status = 'published', channel_id = ?, message_id = ?
                WHERE event_id = ? AND (? IS NULL OR guild_id = ?)
                """,
                (channel_id, message_id, event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def cancel_event(self, event_id: int, guild_id: Optional[int] = None) -> bool:
        """Mark an event as cancelled."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE events SET status = 'cancelled' WHERE event_id = ? AND (? IS NULL OR guild_id = ?)",
                (event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def conclude_event(self, event_id: int, guild_id: Optional[int] = None) -> bool:
        """Mark an event as concluded / completed."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE events SET status = 'concluded' WHERE event_id = ? AND (? IS NULL OR guild_id = ?)",
                (event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def delete_event(self, event_id: int, guild_id: Optional[int] = None) -> bool:
        """Mark an event as deleted / removed."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE events SET status = 'deleted' WHERE event_id = ? AND (? IS NULL OR guild_id = ?)",
                (event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def get_events_for_guild(
        self, guild_id: int, status: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Fetch all events for a guild, optionally filtered by status."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            if status:
                await cursor.execute(
                    "SELECT * FROM events WHERE guild_id = ? AND status = ? ORDER BY event_id DESC LIMIT 25",
                    (guild_id, status),
                )
            else:
                await cursor.execute(
                    "SELECT * FROM events WHERE guild_id = ? AND status != 'deleted' ORDER BY event_id DESC LIMIT 25",
                    (guild_id,),
                )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def set_rsvp(self, event_id: int, user_id: int, user_name: str, response: str, guild_id: Optional[int] = None) -> bool:
        """Set or update a member's RSVP for an event."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO event_rsvps (event_id, user_id, user_name, response, updated_at)
                SELECT ?, ?, ?, ?, ?
                WHERE EXISTS (
                    SELECT 1 FROM events
                    WHERE event_id = ? AND (? IS NULL OR guild_id = ?)
                )
                ON CONFLICT(event_id, user_id) DO UPDATE SET
                    response = excluded.response,
                    user_name = excluded.user_name,
                    updated_at = excluded.updated_at
                """,
                (event_id, user_id, user_name, response, now_iso,
                 event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def get_event_rsvps_summary(self, event_id: int) -> Dict[str, Any]:
        """Get summary count and participant list for an event's RSVPs."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT response, user_name FROM event_rsvps WHERE event_id = ?",
                (event_id,),
            )
            rows = await cursor.fetchall()
            summary: Dict[str, List[str]] = {"going": [], "maybe": [], "cant_attend": []}
            for row in rows:
                resp = row["response"]
                if resp in summary:
                    summary[resp].append(row["user_name"])
            return summary

    async def add_event_question(self, event_id: int, user_id: int, user_name: str, question: str, guild_id: Optional[int] = None) -> Optional[int]:
        """Submit a question for an event into the moderation queue."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO event_questions (event_id, user_id, user_name, question, status, created_at)
                SELECT ?, ?, ?, ?, 'pending', ?
                WHERE EXISTS (
                    SELECT 1 FROM events
                    WHERE event_id = ? AND (? IS NULL OR guild_id = ?)
                )
                """,
                (event_id, user_id, user_name, question, now_iso,
                 event_id, guild_id, guild_id),
            )
            q_id = cursor.lastrowid if cursor.rowcount > 0 else None
            await self._connection.commit()
            return q_id

    async def review_event_question(self, question_id: int, status: str, reviewer_id: int, guild_id: Optional[int] = None) -> bool:
        """Approve or reject a question from the moderation queue."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE event_questions
                SET status = ?, reviewed_by_id = ?
                WHERE question_id = ?
                  AND (? IS NULL OR EXISTS (
                      SELECT 1 FROM events
                      WHERE events.event_id = event_questions.event_id
                        AND events.guild_id = ?
                  ))
                """,
                (status, reviewer_id, question_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    # =========================================================================
    # Phase 3: scheduled-event mirror, reminders, check-in, feedback
    # =========================================================================

    async def set_event_scheduled_id(
        self, event_id: int, scheduled_event_id: Optional[int],
        guild_id: Optional[int] = None,
    ) -> bool:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE events SET scheduled_event_id = ? "
                "WHERE event_id = ? AND (? IS NULL OR guild_id = ?)",
                (scheduled_event_id, event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def set_event_times(
        self, event_id: int, starts_at: Optional[str],
        ends_at: Optional[str], guild_id: Optional[int] = None,
    ) -> bool:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE events SET starts_at = COALESCE(?, starts_at), "
                "ends_at = COALESCE(?, ends_at) "
                "WHERE event_id = ? AND (? IS NULL OR guild_id = ?)",
                (starts_at, ends_at, event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def get_published_events(self) -> List[Dict[str, Any]]:
        """All published events (reminder worker; status filter is the
        cancelled/concluded guard)."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM events WHERE status = 'published' "
                "AND starts_at IS NOT NULL ORDER BY starts_at ASC"
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def get_event_rsvp_users(
        self, event_id: int, responses: Tuple[str, ...]
    ) -> List[Dict[str, Any]]:
        assert self._connection is not None
        placeholders = ",".join("?" for _ in responses)
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                f"SELECT user_id, user_name, response FROM event_rsvps "
                f"WHERE event_id = ? AND response IN ({placeholders})",
                (event_id, *responses),
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def claim_event_reminder(
        self, event_id: int, user_id: int, lead_minutes: int
    ) -> bool:
        """Atomically claim a reminder send; False if already claimed/sent."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT OR IGNORE INTO event_reminder_log "
                "(event_id, user_id, lead_minutes, status, claimed_at) "
                "VALUES (?, ?, ?, 'claimed', ?)",
                (event_id, user_id, lead_minutes, now_iso),
            )
            claimed = cursor.rowcount > 0
            await self._connection.commit()
            return claimed

    async def finish_event_reminder(
        self, event_id: int, user_id: int, lead_minutes: int, status: str
    ) -> None:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE event_reminder_log SET status = ? WHERE event_id = ? "
                "AND user_id = ? AND lead_minutes = ?",
                (status, event_id, user_id, lead_minutes),
            )
            await self._connection.commit()

    async def open_event_checkin(
        self, event_id: int, code: Optional[str],
        guild_id: Optional[int] = None,
    ) -> bool:
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE events SET checkin_code = ?, checkin_opened_at = ?, "
                "checkin_closed_at = NULL WHERE event_id = ? "
                "AND status = 'published' AND (? IS NULL OR guild_id = ?)",
                (code, now_iso, event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def close_event_checkin(
        self, event_id: int, guild_id: Optional[int] = None
    ) -> bool:
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE events SET checkin_closed_at = ? WHERE event_id = ? "
                "AND (? IS NULL OR guild_id = ?)",
                (now_iso, event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def record_attendance(
        self, event_id: int, user_id: int, user_name: str,
        method: str, late: bool = False,
        guild_id: Optional[int] = None,
    ) -> bool:
        """Insert attendance; False if duplicate or wrong guild."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT OR IGNORE INTO event_attendance
                    (event_id, user_id, user_name, method, late, checked_in_at)
                SELECT ?, ?, ?, ?, ?, ?
                WHERE EXISTS (
                    SELECT 1 FROM events
                    WHERE event_id = ? AND (? IS NULL OR guild_id = ?)
                )
                """,
                (event_id, user_id, user_name, method, 1 if late else 0,
                 now_iso, event_id, guild_id, guild_id),
            )
            inserted = cursor.rowcount > 0
            await self._connection.commit()
            return inserted

    async def get_event_attendance(self, event_id: int) -> List[Dict[str, Any]]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM event_attendance WHERE event_id = ? "
                "ORDER BY checked_in_at ASC",
                (event_id,),
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def claim_feedback_prompt(self, event_id: int, user_id: int) -> bool:
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT OR IGNORE INTO event_feedback_prompts "
                "(event_id, user_id, prompted_at) VALUES (?, ?, ?)",
                (event_id, user_id, now_iso),
            )
            claimed = cursor.rowcount > 0
            await self._connection.commit()
            return claimed

    async def get_feedback_prompts(self, event_id: int) -> List[Dict[str, Any]]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM event_feedback_prompts WHERE event_id = ?",
                (event_id,),
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def mark_feedback_reminded(self, event_id: int, user_id: int) -> None:
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE event_feedback_prompts SET reminded_at = ? "
                "WHERE event_id = ? AND user_id = ?",
                (now_iso, event_id, user_id),
            )
            await self._connection.commit()

    async def get_concluded_events_for_feedback(self) -> List[Dict[str, Any]]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM events WHERE status = 'concluded' "
                "AND feedback_prompted_at IS NOT NULL"
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def mark_event_feedback_prompted(
        self, event_id: int, guild_id: Optional[int] = None
    ) -> bool:
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE events SET feedback_prompted_at = ? WHERE event_id = ? "
                "AND feedback_prompted_at IS NULL "
                "AND (? IS NULL OR guild_id = ?)",
                (now_iso, event_id, guild_id, guild_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    async def upsert_event_feedback(
        self, event_id: int, user_id: int, user_name: str,
        rating: Optional[int] = None, comment: Optional[str] = None,
    ) -> None:
        """One response per member; rating/comment update independently so
        tapping a star then adding text (or editing either) keeps both."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO event_feedback
                    (event_id, user_id, user_name, rating, comment,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id, user_id) DO UPDATE SET
                    user_name = excluded.user_name,
                    rating = COALESCE(excluded.rating, event_feedback.rating),
                    comment = COALESCE(excluded.comment, event_feedback.comment),
                    updated_at = excluded.updated_at
                """,
                (event_id, user_id, user_name, rating, comment,
                 now_iso, now_iso),
            )
            await self._connection.commit()

    async def get_event_feedback(self, event_id: int) -> List[Dict[str, Any]]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM event_feedback WHERE event_id = ? "
                "ORDER BY updated_at ASC",
                (event_id,),
            )
            return [dict(r) for r in await cursor.fetchall()]

    # =========================================================================
    # Reminders Operations
    # =========================================================================

    async def create_reminder(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        remind_at: str,
        message: str,
        is_activity: bool = False,
    ) -> int:
        """Create a scheduled reminder."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO reminders (guild_id, user_id, channel_id, remind_at, message, is_activity)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (guild_id, user_id, channel_id, remind_at, message, 1 if is_activity else 0),
            )
            r_id = cursor.lastrowid
            await self._connection.commit()
            assert r_id is not None
            return r_id

    async def get_due_reminders(self) -> List[Dict[str, Any]]:
        """Fetch all reminders whose scheduled time has passed and have not been delivered."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM reminders WHERE delivered = 0 AND attempts < 5 AND remind_at <= ?",
                (now_iso,),
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def mark_reminder_attempt_failed(self, reminder_id: int) -> None:
        """Count a failed delivery attempt; get_due_reminders stops at 5."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE reminders SET attempts = attempts + 1 WHERE reminder_id = ?",
                (reminder_id,),
            )
            await self._connection.commit()

    async def mark_reminder_delivered(self, reminder_id: int) -> None:
        """Mark a reminder as delivered."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE reminders SET delivered = 1 WHERE reminder_id = ?",
                (reminder_id,),
            )
            await self._connection.commit()

    # =========================================================================
    # Google Sheets Offline Retry Queue
    # =========================================================================

    async def enqueue_sheet_record(self, ticket_id: str, payload: Dict[str, Any]) -> int:
        """Enqueue a ticket outcome record for Google Sheets sync."""
        assert self._connection is not None
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO sheets_queue (ticket_id, payload, created_at)
                VALUES (?, ?, ?)
                """,
                (ticket_id, json.dumps(payload), now_iso),
            )
            row_id = cursor.lastrowid
            await self._connection.commit()
            assert row_id is not None
            return row_id

    async def get_pending_sheet_records(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Fetch pending records waiting to sync to Google Sheets."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM sheets_queue WHERE status = 'pending' AND attempts < 5 ORDER BY id ASC LIMIT ?",
                (limit,),
            )
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def update_sheet_record_status(
        self, record_id: int, status: str, error: Optional[str] = None
    ) -> None:
        """Update retry count and status of a sheets queue record."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                UPDATE sheets_queue
                SET status = ?, attempts = attempts + 1, last_error = ?
                WHERE id = ?
                """,
                (status, error, record_id),
            )
            await self._connection.commit()


    # =========================================================================
    # Anti-spam Operations (Phase 1)
    # =========================================================================

    async def record_spam_offense(
        self, guild_id: int, user_id: int, user_name: str,
        kind: str, detail: str = "", decay_days: int = 30,
    ) -> int:
        """Record an offense; return the user's count inside the decay window."""
        assert self._connection is not None
        now = datetime.now(timezone.utc)
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT INTO spam_offenses (guild_id, user_id, user_name, kind, detail, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (guild_id, user_id, user_name, kind, detail[:500], now.isoformat()),
            )
            await self._connection.commit()
        return await self.count_spam_offenses(guild_id, user_id, decay_days)

    async def count_spam_offenses(
        self, guild_id: int, user_id: int, decay_days: int = 30
    ) -> int:
        """Offenses inside the decay window (older ones no longer escalate)."""
        assert self._connection is not None
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(decay_days, 0))).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT COUNT(*) FROM spam_offenses"
                " WHERE guild_id = ? AND user_id = ? AND created_at >= ?",
                (guild_id, user_id, cutoff),
            )
            row = await cursor.fetchone()
            return int(row[0]) if row else 0

    async def get_recent_spam_offenses(
        self, guild_id: int, user_id: Optional[int] = None, limit: int = 10
    ) -> List[Dict[str, Any]]:
        """Most recent offenses for a guild, optionally for one user."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            if user_id is not None:
                await cursor.execute(
                    "SELECT * FROM spam_offenses WHERE guild_id = ? AND user_id = ?"
                    " ORDER BY offense_id DESC LIMIT ?",
                    (guild_id, user_id, limit),
                )
            else:
                await cursor.execute(
                    "SELECT * FROM spam_offenses WHERE guild_id = ?"
                    " ORDER BY offense_id DESC LIMIT ?",
                    (guild_id, limit),
                )
            return [dict(r) for r in await cursor.fetchall()]

    async def clear_spam_offenses(self, guild_id: int, user_id: int) -> int:
        """Wipe a user's offense history (admin reset). Returns rows removed."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "DELETE FROM spam_offenses WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            removed = cursor.rowcount
            await self._connection.commit()
            return removed

    async def save_spam_ban_alert(self, message_id: int, guild_id: int, user_id: int) -> None:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT OR REPLACE INTO spam_ban_alerts"
                " (message_id, guild_id, user_id, created_at) VALUES (?, ?, ?, ?)",
                (message_id, guild_id, user_id, datetime.now(timezone.utc).isoformat()),
            )
            await self._connection.commit()

    async def get_spam_ban_alert(self, message_id: int) -> Optional[Dict[str, Any]]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM spam_ban_alerts WHERE message_id = ?", (message_id,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def resolve_spam_ban_alert(self, message_id: int, resolved_by_id: int) -> bool:
        """Mark an alert handled; False if it was already resolved."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE spam_ban_alerts SET resolved_by_id = ?, resolved_at = ?"
                " WHERE message_id = ? AND resolved_by_id IS NULL",
                (resolved_by_id, datetime.now(timezone.utc).isoformat(), message_id),
            )
            updated = cursor.rowcount > 0
            await self._connection.commit()
            return updated

    # =========================================================================
    # Onboarding Operations (Phase 2)
    # =========================================================================

    async def upsert_member_profile(
        self, guild_id: int, user_id: int, user_name: str = "",
        joined_at: Optional[str] = None,
    ) -> None:
        """Create/refresh a member profile. Birthday fields are preserved;
        joined_at only fills in when previously unknown or explicitly given
        for a (re)join."""
        assert self._connection is not None
        now = datetime.now(timezone.utc).isoformat()
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                INSERT INTO member_profiles
                    (guild_id, user_id, user_name, joined_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    user_name = CASE WHEN excluded.user_name != ''
                                     THEN excluded.user_name ELSE user_name END,
                    joined_at = COALESCE(excluded.joined_at, joined_at),
                    updated_at = excluded.updated_at
                """,
                (guild_id, user_id, user_name, joined_at, now, now),
            )
            await self._connection.commit()

    async def get_member_profile(
        self, guild_id: int, user_id: int
    ) -> Optional[Dict[str, Any]]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM member_profiles WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def set_member_interests(
        self, guild_id: int, user_id: int, interests: List[str]
    ) -> List[str]:
        """Replace a member's interest set; returns the stored set sorted."""
        assert self._connection is not None
        now = datetime.now(timezone.utc).isoformat()
        clean = sorted({str(i).strip() for i in interests if str(i).strip()})
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "DELETE FROM member_interests WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            await cursor.executemany(
                "INSERT INTO member_interests (guild_id, user_id, interest, created_at)"
                " VALUES (?, ?, ?, ?)",
                [(guild_id, user_id, interest, now) for interest in clean],
            )
            await self._connection.commit()
        return clean

    async def get_member_interests(self, guild_id: int, user_id: int) -> List[str]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT interest FROM member_interests"
                " WHERE guild_id = ? AND user_id = ? ORDER BY interest",
                (guild_id, user_id),
            )
            return [r[0] for r in await cursor.fetchall()]

    async def get_all_member_interests(
        self, guild_id: int
    ) -> Dict[int, List[str]]:
        """user_id -> interests, for the compact member directory."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT user_id, interest FROM member_interests"
                " WHERE guild_id = ? ORDER BY interest",
                (guild_id,),
            )
            result: Dict[int, List[str]] = {}
            for user_id, interest in await cursor.fetchall():
                result.setdefault(int(user_id), []).append(interest)
            return result

    async def get_interest_counts(self, guild_id: int) -> Dict[str, int]:
        """interest -> member count, for committee event planning."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT interest, COUNT(*) FROM member_interests"
                " WHERE guild_id = ? GROUP BY interest",
                (guild_id,),
            )
            return {r[0]: int(r[1]) for r in await cursor.fetchall()}

    async def get_members_without_interests(
        self, guild_id: int, limit: int = 25
    ) -> List[Dict[str, Any]]:
        """Known profiles with no interests picked yet (newest first)."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT p.* FROM member_profiles p
                WHERE p.guild_id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM member_interests i
                      WHERE i.guild_id = p.guild_id AND i.user_id = p.user_id
                  )
                ORDER BY COALESCE(p.joined_at, p.created_at) DESC
                LIMIT ?
                """,
                (guild_id, limit),
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def count_member_profiles(self, guild_id: int) -> int:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT COUNT(*) FROM member_profiles WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cursor.fetchone()
            return int(row[0]) if row else 0

    async def get_recent_joiners(
        self, guild_id: int, limit: int = 10
    ) -> List[Dict[str, Any]]:
        """Most recent joiners, each with an 'interests' list attached."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                """
                SELECT * FROM member_profiles
                WHERE guild_id = ? AND joined_at IS NOT NULL
                ORDER BY joined_at DESC LIMIT ?
                """,
                (guild_id, limit),
            )
            rows = [dict(r) for r in await cursor.fetchall()]
        for row in rows:
            row["interests"] = await self.get_member_interests(guild_id, row["user_id"])
        return rows

    async def set_member_birthday(
        self, guild_id: int, user_id: int,
        month: Optional[int], day: Optional[int], share: bool = False,
    ) -> None:
        """Set (month/day only) or clear (month=None) a birthday. Sharing
        (announcements + /whois) is opt-in via ``share``."""
        assert self._connection is not None
        await self.upsert_member_profile(guild_id, user_id)
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "UPDATE member_profiles SET birthday_month = ?, birthday_day = ?,"
                " birthday_share = ?, updated_at = ?"
                " WHERE guild_id = ? AND user_id = ?",
                (
                    month, day, 1 if (share and month) else 0,
                    datetime.now(timezone.utc).isoformat(), guild_id, user_id,
                ),
            )
            await self._connection.commit()

    async def get_birthdays_on(
        self, guild_id: int, month: int, day: int
    ) -> List[Dict[str, Any]]:
        """Members with a shared birthday on this month/day (opt-in only)."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM member_profiles WHERE guild_id = ?"
                " AND birthday_month = ? AND birthday_day = ?"
                " AND birthday_share = 1",
                (guild_id, month, day),
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def get_profiles_with_joined_at(
        self, guild_id: int
    ) -> List[Dict[str, Any]]:
        """All profiles with a join date (anniversary due-check input)."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "SELECT * FROM member_profiles"
                " WHERE guild_id = ? AND joined_at IS NOT NULL",
                (guild_id,),
            )
            return [dict(r) for r in await cursor.fetchall()]

    async def claim_celebration(
        self, guild_id: int, user_id: int, kind: str, year: int
    ) -> bool:
        """True if this celebration is newly claimed (announce it); False if
        it was already announced this year."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT OR IGNORE INTO celebration_log"
                " (guild_id, user_id, kind, year, announced_at) VALUES (?, ?, ?, ?, ?)",
                (guild_id, user_id, kind, year,
                 datetime.now(timezone.utc).isoformat()),
            )
            claimed = cursor.rowcount > 0
            await self._connection.commit()
            return claimed

    # -- Phase 4 club operations ------------------------------------------
    # Generic helpers keep the many small tables uniform; every query is
    # guild-scoped where a guild_id exists.

    async def _ops_insert(self, sql: str, params: Tuple[Any, ...]) -> int:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(sql, params)
            row_id = int(cursor.lastrowid or 0)
            await self._connection.commit()
            return row_id

    async def _ops_one(
        self, sql: str, params: Tuple[Any, ...]
    ) -> Optional[Dict[str, Any]]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(sql, params)
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def _ops_all(
        self, sql: str, params: Tuple[Any, ...]
    ) -> List[Dict[str, Any]]:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(sql, params)
            return [dict(r) for r in await cursor.fetchall()]

    async def _ops_update(self, sql: str, params: Tuple[Any, ...]) -> bool:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(sql, params)
            changed = cursor.rowcount > 0
            await self._connection.commit()
            return changed

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    # Meetings
    async def create_meeting(self, guild_id, title, agenda, created_by_id,
                             created_by_name="", channel_id=None) -> int:
        return await self._ops_insert(
            "INSERT INTO meetings (guild_id,title,agenda,created_by_id,"
            "created_by_name,channel_id,started_at) VALUES (?,?,?,?,?,?,?)",
            (guild_id, title, agenda, created_by_id, created_by_name,
             channel_id, self._now()))

    async def get_meeting(self, guild_id, meeting_id):
        return await self._ops_one(
            "SELECT * FROM meetings WHERE guild_id=? AND id=?",
            (guild_id, meeting_id))

    async def get_meeting_by_message(self, guild_id, message_id):
        return await self._ops_one(
            "SELECT * FROM meetings WHERE guild_id=? AND message_id=?",
            (guild_id, message_id))

    async def set_meeting_message(self, guild_id, meeting_id, channel_id, message_id):
        return await self._ops_update(
            "UPDATE meetings SET channel_id=?,message_id=? WHERE guild_id=? AND id=?",
            (channel_id, message_id, guild_id, meeting_id))

    async def record_meeting_attendance(self, meeting_id, user_id, user_name="") -> bool:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT OR IGNORE INTO meeting_attendance VALUES (?,?,?,?)",
                (meeting_id, user_id, user_name, self._now()))
            added = cursor.rowcount > 0
            await self._connection.commit()
            return added

    async def get_meeting_attendance(self, meeting_id):
        return await self._ops_all(
            "SELECT * FROM meeting_attendance WHERE meeting_id=? ORDER BY checked_in_at",
            (meeting_id,))

    async def end_meeting(self, guild_id, meeting_id, notes="", decisions="") -> bool:
        return await self._ops_update(
            "UPDATE meetings SET status='ended',notes=?,decisions=?,ended_at=? "
            "WHERE guild_id=? AND id=? AND status='open'",
            (notes, decisions, self._now(), guild_id, meeting_id))

    async def set_meeting_minutes_message(self, guild_id, meeting_id, channel_id, message_id):
        return await self._ops_update(
            "UPDATE meetings SET minutes_channel_id=?,minutes_message_id=? "
            "WHERE guild_id=? AND id=?",
            (channel_id, message_id, guild_id, meeting_id))

    async def list_meetings(self, guild_id, limit=10):
        return await self._ops_all(
            "SELECT * FROM meetings WHERE guild_id=? ORDER BY id DESC LIMIT ?",
            (guild_id, int(limit)))

    # Tasks (meeting action items are tasks with meeting_id set)
    async def create_task(self, guild_id, title, assignee_id, created_by_id,
                          assignee_name="", description="", deadline=None,
                          meeting_id=None) -> int:
        return await self._ops_insert(
            "INSERT INTO club_tasks (guild_id,title,description,assignee_id,"
            "assignee_name,created_by_id,deadline,meeting_id,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (guild_id, title, description, assignee_id, assignee_name,
             created_by_id, deadline, meeting_id, self._now()))

    async def get_task(self, guild_id, task_id):
        return await self._ops_one(
            "SELECT * FROM club_tasks WHERE guild_id=? AND id=?",
            (guild_id, task_id))

    async def get_task_by_message(self, guild_id, message_id):
        return await self._ops_one(
            "SELECT * FROM club_tasks WHERE guild_id=? AND message_id=?",
            (guild_id, message_id))

    async def set_task_message(self, guild_id, task_id, message_id):
        return await self._ops_update(
            "UPDATE club_tasks SET message_id=? WHERE guild_id=? AND id=?",
            (message_id, guild_id, task_id))

    async def set_task_status(self, guild_id, task_id, status, actor_id) -> bool:
        if status == "done":
            return await self._ops_update(
                "UPDATE club_tasks SET status='done',completed_at=?,"
                "completed_by_id=? WHERE guild_id=? AND id=? AND status!='done'",
                (self._now(), actor_id, guild_id, task_id))
        return await self._ops_update(
            "UPDATE club_tasks SET status=?,completed_at=NULL,"
            "completed_by_id=NULL WHERE guild_id=? AND id=?",
            (status, guild_id, task_id))

    async def list_tasks(self, guild_id, assignee_id=None, status=None,
                         overdue_before=None, limit=50):
        sql = "SELECT * FROM club_tasks WHERE guild_id=?"
        params: List[Any] = [guild_id]
        if assignee_id is not None:
            sql += " AND assignee_id=?"; params.append(assignee_id)
        if status is not None:
            sql += " AND status=?"; params.append(status)
        if overdue_before is not None:
            sql += (" AND status!='done' AND deadline IS NOT NULL "
                    "AND deadline<?"); params.append(overdue_before)
        sql += " ORDER BY COALESCE(deadline,'9999'), id LIMIT ?"
        params.append(int(limit))
        return await self._ops_all(sql, tuple(params))

    async def claim_task_nudge(self, guild_id, task_id, nudge_date) -> bool:
        """Once per task per day: True only for the first claim that day."""
        return await self._ops_update(
            "UPDATE club_tasks SET last_nudge_date=? WHERE guild_id=? AND id=? "
            "AND status!='done' AND (last_nudge_date IS NULL OR last_nudge_date<?)",
            (nudge_date, guild_id, task_id, nudge_date))

    # Polls & elections (ballots carry no user_id; see schema note)
    async def create_poll(self, guild_id, kind, question, options,
                          created_by_id, multi_choice=False, hide_results=True,
                          allow_vote_change=True, eligible_role=None,
                          closes_at=None, channel_id=None) -> int:
        return await self._ops_insert(
            "INSERT INTO polls (guild_id,kind,question,options_json,"
            "multi_choice,hide_results,allow_vote_change,eligible_role,"
            "created_by_id,channel_id,closes_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (guild_id, kind, question, json.dumps(list(options)),
             int(multi_choice), int(hide_results), int(allow_vote_change),
             eligible_role, created_by_id, channel_id, closes_at, self._now()))

    async def get_poll(self, guild_id, poll_id):
        return await self._ops_one(
            "SELECT * FROM polls WHERE guild_id=? AND id=?", (guild_id, poll_id))

    async def get_poll_by_message(self, guild_id, message_id):
        return await self._ops_one(
            "SELECT * FROM polls WHERE guild_id=? AND message_id=?",
            (guild_id, message_id))

    async def set_poll_message(self, guild_id, poll_id, channel_id, message_id):
        return await self._ops_update(
            "UPDATE polls SET channel_id=?,message_id=? WHERE guild_id=? AND id=?",
            (channel_id, message_id, guild_id, poll_id))

    async def has_voted(self, poll_id, user_id) -> bool:
        row = await self._ops_one(
            "SELECT 1 AS x FROM poll_voters WHERE poll_id=? AND user_id=?",
            (poll_id, user_id))
        return row is not None

    async def record_ballot(self, poll_id, user_id, voter_key, choices) -> bool:
        """Store participation and ballot in separate tables. Returns True
        if this is the voter's first ballot on the poll."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT OR IGNORE INTO poll_voters VALUES (?,?,?)",
                (poll_id, user_id, self._now()))
            first = cursor.rowcount > 0
            await cursor.execute(
                "INSERT INTO poll_ballots VALUES (?,?,?,?) "
                "ON CONFLICT(poll_id,voter_key) DO UPDATE SET "
                "choices_json=excluded.choices_json,updated_at=excluded.updated_at",
                (poll_id, voter_key, json.dumps(list(choices)), self._now()))
            await self._connection.commit()
            return first

    async def get_poll_counts(self, poll_id, option_count) -> List[int]:
        counts = [0] * option_count
        for row in await self._ops_all(
                "SELECT choices_json FROM poll_ballots WHERE poll_id=?",
                (poll_id,)):
            for idx in json.loads(row["choices_json"]):
                if 0 <= int(idx) < option_count:
                    counts[int(idx)] += 1
        return counts

    async def get_poll_turnout(self, poll_id) -> int:
        row = await self._ops_one(
            "SELECT COUNT(*) AS n FROM poll_voters WHERE poll_id=?", (poll_id,))
        return int(row["n"]) if row else 0

    async def claim_poll_close(self, guild_id, poll_id) -> bool:
        """Exactly one closer (manual or worker) wins."""
        return await self._ops_update(
            "UPDATE polls SET status='closed',closed_at=?,close_claimed=1 "
            "WHERE guild_id=? AND id=? AND status='open'",
            (self._now(), guild_id, poll_id))

    async def get_due_polls(self, now_iso):
        return await self._ops_all(
            "SELECT * FROM polls WHERE status='open' AND closes_at IS NOT NULL "
            "AND closes_at<=?", (now_iso,))

    # Announcement approval (audit trail is the row itself)
    async def create_announcement(self, guild_id, title, body, target_channel,
                                  mention_everyone, drafter_id,
                                  drafter_name="") -> int:
        return await self._ops_insert(
            "INSERT INTO announcements (guild_id,title,body,target_channel,"
            "mention_everyone,drafter_id,drafter_name,created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (guild_id, title, body, target_channel, int(mention_everyone),
             drafter_id, drafter_name, self._now()))

    async def get_announcement(self, guild_id, announcement_id):
        return await self._ops_one(
            "SELECT * FROM announcements WHERE guild_id=? AND id=?",
            (guild_id, announcement_id))

    async def get_announcement_by_message(self, guild_id, message_id):
        return await self._ops_one(
            "SELECT * FROM announcements WHERE guild_id=? "
            "AND approval_message_id=?", (guild_id, message_id))

    async def set_announcement_approval_message(self, guild_id, announcement_id,
                                                channel_id, message_id):
        return await self._ops_update(
            "UPDATE announcements SET approval_channel_id=?,"
            "approval_message_id=? WHERE guild_id=? AND id=?",
            (channel_id, message_id, guild_id, announcement_id))

    async def update_announcement_draft(self, guild_id, announcement_id,
                                        title, body) -> bool:
        return await self._ops_update(
            "UPDATE announcements SET title=?,body=? WHERE guild_id=? AND id=? "
            "AND status='pending'", (title, body, guild_id, announcement_id))

    async def decide_announcement(self, guild_id, announcement_id, status,
                                  decided_by_id, reason=None) -> bool:
        """pending -> approved/rejected exactly once."""
        return await self._ops_update(
            "UPDATE announcements SET status=?,decided_by_id=?,"
            "decision_reason=?,decided_at=? WHERE guild_id=? AND id=? "
            "AND status='pending'",
            (status, decided_by_id, reason, self._now(),
             guild_id, announcement_id))

    async def mark_announcement_posted(self, guild_id, announcement_id,
                                       channel_id, message_id) -> bool:
        return await self._ops_update(
            "UPDATE announcements SET status='posted',posted_channel_id=?,"
            "posted_message_id=? WHERE guild_id=? AND id=? AND status='approved'",
            (channel_id, message_id, guild_id, announcement_id))

    # Budget (integer paisa; void, never hard-delete)
    async def add_budget_entry(self, guild_id, kind, amount_paisa, category,
                               note, entry_date, created_by_id,
                               created_by_name="") -> int:
        return await self._ops_insert(
            "INSERT INTO budget_entries (guild_id,kind,amount_paisa,category,"
            "note,entry_date,created_by_id,created_by_name,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (guild_id, kind, int(amount_paisa), category, note, entry_date,
             created_by_id, created_by_name, self._now()))

    async def get_budget_entry(self, guild_id, entry_id):
        return await self._ops_one(
            "SELECT * FROM budget_entries WHERE guild_id=? AND id=?",
            (guild_id, entry_id))

    async def void_budget_entry(self, guild_id, entry_id, voided_by_id,
                                reason) -> bool:
        return await self._ops_update(
            "UPDATE budget_entries SET voided_by_id=?,void_reason=? "
            "WHERE guild_id=? AND id=? AND voided_by_id IS NULL",
            (voided_by_id, reason, guild_id, entry_id))

    async def list_budget_entries(self, guild_id, month=None, limit=500):
        if month:
            return await self._ops_all(
                "SELECT * FROM budget_entries WHERE guild_id=? "
                "AND substr(entry_date,1,7)=? ORDER BY entry_date,id LIMIT ?",
                (guild_id, month, int(limit)))
        return await self._ops_all(
            "SELECT * FROM budget_entries WHERE guild_id=? "
            "ORDER BY entry_date,id LIMIT ?", (guild_id, int(limit)))

    # Equipment / room booking
    async def add_bookable_item(self, guild_id, name, kind, description,
                                created_by_id) -> int:
        return await self._ops_insert(
            "INSERT INTO bookable_items (guild_id,name,kind,description,"
            "created_by_id,created_at) VALUES (?,?,?,?,?,?)",
            (guild_id, name, kind, description, created_by_id, self._now()))

    async def list_bookable_items(self, guild_id, active_only=True):
        sql = "SELECT * FROM bookable_items WHERE guild_id=?"
        if active_only:
            sql += " AND active=1"
        return await self._ops_all(sql + " ORDER BY kind,name", (guild_id,))

    async def get_bookable_item(self, guild_id, item_id):
        return await self._ops_one(
            "SELECT * FROM bookable_items WHERE guild_id=? AND id=?",
            (guild_id, item_id))

    async def find_bookable_item(self, guild_id, name):
        return await self._ops_one(
            "SELECT * FROM bookable_items WHERE guild_id=? AND active=1 "
            "AND lower(name)=lower(?)", (guild_id, name))

    async def deactivate_bookable_item(self, guild_id, item_id) -> bool:
        return await self._ops_update(
            "UPDATE bookable_items SET active=0 WHERE guild_id=? AND id=? "
            "AND active=1", (guild_id, item_id))

    async def find_booking_conflict(self, guild_id, item_id, start_at, end_at):
        """Overlap: existing.start < new.end AND new.start < existing.end.
        Back-to-back bookings (end == start) do not conflict."""
        return await self._ops_one(
            "SELECT * FROM bookings WHERE guild_id=? AND item_id=? "
            "AND status='active' AND start_at<? AND ?<end_at "
            "ORDER BY start_at LIMIT 1",
            (guild_id, item_id, end_at, start_at))

    async def create_booking(self, guild_id, item_id, user_id, user_name,
                             start_at, end_at, purpose="") -> int:
        return await self._ops_insert(
            "INSERT INTO bookings (guild_id,item_id,user_id,user_name,"
            "start_at,end_at,purpose,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (guild_id, item_id, user_id, user_name, start_at, end_at,
             purpose, self._now()))

    async def get_booking(self, guild_id, booking_id):
        return await self._ops_one(
            "SELECT * FROM bookings WHERE guild_id=? AND id=?",
            (guild_id, booking_id))

    async def cancel_booking(self, guild_id, booking_id) -> bool:
        return await self._ops_update(
            "UPDATE bookings SET status='cancelled' WHERE guild_id=? AND id=? "
            "AND status='active'", (guild_id, booking_id))

    async def list_bookings(self, guild_id, item_id=None, upcoming_after=None,
                            limit=50):
        sql = ("SELECT b.*, i.name AS item_name FROM bookings b "
               "JOIN bookable_items i ON i.id=b.item_id "
               "WHERE b.guild_id=? AND b.status='active'")
        params: List[Any] = [guild_id]
        if item_id is not None:
            sql += " AND b.item_id=?"; params.append(item_id)
        if upcoming_after is not None:
            sql += " AND b.end_at>?"; params.append(upcoming_after)
        sql += " ORDER BY b.start_at LIMIT ?"; params.append(int(limit))
        return await self._ops_all(sql, tuple(params))

    async def claim_booking_reminders(self, window_start, window_end):
        """Bookings starting in (window_start, window_end] not yet reminded;
        claimed atomically per row before any DM is sent."""
        rows = await self._ops_all(
            "SELECT b.*, i.name AS item_name FROM bookings b "
            "JOIN bookable_items i ON i.id=b.item_id "
            "WHERE b.status='active' AND b.reminder_claimed=0 "
            "AND b.start_at>? AND b.start_at<=?",
            (window_start, window_end))
        claimed = []
        for row in rows:
            if await self._ops_update(
                    "UPDATE bookings SET reminder_claimed=1 WHERE id=? "
                    "AND reminder_claimed=0", (row["id"],)):
                claimed.append(row)
        return claimed

    # Resource library
    async def add_resource(self, guild_id, title, url, category, description,
                           added_by_id, added_by_name="") -> int:
        return await self._ops_insert(
            "INSERT INTO resources (guild_id,title,url,category,description,"
            "added_by_id,added_by_name,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (guild_id, title, url, category, description, added_by_id,
             added_by_name, self._now()))

    async def get_resource(self, guild_id, resource_id):
        return await self._ops_one(
            "SELECT * FROM resources WHERE guild_id=? AND id=?",
            (guild_id, resource_id))

    async def search_resources(self, guild_id, keyword=None, category=None,
                               limit=25):
        sql = "SELECT * FROM resources WHERE guild_id=?"
        params: List[Any] = [guild_id]
        if category:
            sql += " AND lower(category)=lower(?)"; params.append(category)
        if keyword:
            like = f"%{keyword.lower()}%"
            sql += (" AND (lower(title) LIKE ? OR lower(description) LIKE ? "
                    "OR lower(category) LIKE ?)")
            params.extend([like, like, like])
        sql += " ORDER BY category,title LIMIT ?"; params.append(int(limit))
        return await self._ops_all(sql, tuple(params))

    async def delete_resource(self, guild_id, resource_id) -> bool:
        return await self._ops_update(
            "DELETE FROM resources WHERE guild_id=? AND id=?",
            (guild_id, resource_id))

    # -- Phase 5 support + dashboard -------------------------------------

    async def record_ticket_message(self, ticket_id, is_staff=False,
                                    is_requester=False, timestamp=None):
        """Track staff/requester message times for escalation + stats.
        First staff reply is set once; last-* always advance."""
        ts = timestamp or self._now()
        if is_staff:
            await self._ops_update(
                "UPDATE tickets SET last_staff_reply_at=?,"
                " first_staff_reply_at=COALESCE(first_staff_reply_at,?)"
                " WHERE ticket_id=?", (ts, ts, ticket_id))
        if is_requester:
            await self._ops_update(
                "UPDATE tickets SET last_requester_message_at=?"
                " WHERE ticket_id=?", (ts, ticket_id))

    async def upsert_transcript(self, ticket_id, guild_id, sensitive, kind,
                                text, message_count, status="captured",
                                error=None):
        """Store/refresh a transcript. A retry of closure re-captures and
        overwrites, but never downgrades an already-posted transcript."""
        await self._ops_update(
            "INSERT INTO ticket_transcripts (ticket_id,guild_id,sensitive,"
            "kind,status,text,message_count,error,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(ticket_id) DO UPDATE SET"
            " sensitive=excluded.sensitive, kind=excluded.kind,"
            " status=CASE WHEN ticket_transcripts.status='posted'"
            "             THEN 'posted' ELSE excluded.status END,"
            " text=excluded.text, message_count=excluded.message_count,"
            " error=excluded.error",
            (ticket_id, guild_id, 1 if sensitive else 0, kind, status,
             text, int(message_count), error, self._now()))
        return await self.get_transcript(ticket_id)

    async def get_transcript(self, ticket_id):
        return await self._ops_one(
            "SELECT * FROM ticket_transcripts WHERE ticket_id=? COLLATE NOCASE",
            (ticket_id,))

    async def mark_transcript_posted(self, ticket_id, channel_id, message_id):
        return await self._ops_update(
            "UPDATE ticket_transcripts SET status='posted', error=NULL,"
            " archive_channel_id=?, archive_message_id=?, posted_at=?"
            " WHERE ticket_id=?",
            (channel_id, message_id, self._now(), ticket_id))

    async def mark_transcript_failed(self, ticket_id, error):
        return await self._ops_update(
            "UPDATE ticket_transcripts SET status='failed', error=?"
            " WHERE ticket_id=? AND status!='posted'",
            (str(error)[:500], ticket_id))

    async def list_transcripts_older_than(self, cutoff_iso):
        return await self._ops_all(
            "SELECT * FROM ticket_transcripts WHERE status='posted'"
            " AND posted_at IS NOT NULL AND posted_at<?", (cutoff_iso,))

    async def purge_transcript(self, ticket_id):
        return await self._ops_update(
            "UPDATE ticket_transcripts SET status='purged', text='',"
            " archive_message_id=NULL WHERE ticket_id=?", (ticket_id,))

    async def claim_rating_prompt(self, ticket_id, guild_id, requester_id,
                                  sensitive) -> bool:
        """Insert the rating row (prompt claim). False if already prompted,
        so closure retries never DM the requester twice."""
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT OR IGNORE INTO ticket_ratings (ticket_id,guild_id,"
                "requester_id,sensitive,prompted_at) VALUES (?,?,?,?,?)",
                (ticket_id, guild_id, requester_id,
                 1 if sensitive else 0, self._now()))
            claimed = cursor.rowcount > 0
            await self._connection.commit()
            return claimed

    async def get_rating(self, ticket_id):
        return await self._ops_one(
            "SELECT * FROM ticket_ratings WHERE ticket_id=? COLLATE NOCASE", (ticket_id,))

    async def upsert_rating(self, ticket_id, rating=None, comment=None):
        now = self._now()
        return await self._ops_update(
            "UPDATE ticket_ratings SET"
            " rating=COALESCE(?,rating), comment=COALESCE(?,comment),"
            " created_at=COALESCE(created_at,?), updated_at=?"
            " WHERE ticket_id=? COLLATE NOCASE",
            (rating, comment, now, now, ticket_id))

    async def list_ratings(self, guild_id, limit=200):
        return await self._ops_all(
            "SELECT * FROM ticket_ratings WHERE guild_id=?"
            " AND rating IS NOT NULL ORDER BY updated_at DESC LIMIT ?",
            (guild_id, int(limit)))

    async def claim_escalation(self, ticket_id, kind, anchor_at,
                               level) -> bool:
        assert self._connection is not None
        async with self._connection.cursor() as cursor:
            await cursor.execute(
                "INSERT OR IGNORE INTO ticket_escalations (ticket_id,kind,"
                "anchor_at,level,claimed_at) VALUES (?,?,?,?,?)",
                (ticket_id, kind, anchor_at, int(level), self._now()))
            claimed = cursor.rowcount > 0
            await self._connection.commit()
            return claimed

    async def get_escalation_candidates(self):
        return await self._ops_all(
            "SELECT * FROM tickets WHERE status IN"
            " ('pending_review','open') ORDER BY created_at", ())

    async def get_dashboard_data(self, guild_id, now=None,
                                 inactive_days=60, inactive_limit=10):
        """Aggregates for !dashboard. All guild-scoped, no external calls.
        Times are ISO UTC strings; averages computed in Python."""
        now = now or datetime.now(timezone.utc)
        since30 = (now - timedelta(days=30)).isoformat()
        data: Dict[str, Any] = {}

        row = await self._ops_one(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN joined_at>=? THEN 1 ELSE 0 END) AS joined_30d"
            " FROM member_profiles WHERE guild_id=?",
            (since30, guild_id))
        data["members_total"] = int(row["total"] or 0) if row else 0
        data["joined_30d"] = int(row["joined_30d"] or 0) if row else 0
        data["interest_counts"] = await self.get_interest_counts(guild_id)

        # Last 5 past/published events + next upcoming, with RSVP-going,
        # checked-in count and feedback average per event.
        event_sql = (
            "SELECT e.*, "
            " (SELECT COUNT(*) FROM event_rsvps r WHERE r.event_id=e.event_id"
            "   AND r.response='going') AS going,"
            " (SELECT COUNT(*) FROM event_attendance a"
            "   WHERE a.event_id=e.event_id) AS attended,"
            " (SELECT AVG(f.rating) FROM event_feedback f"
            "   WHERE f.event_id=e.event_id AND f.rating IS NOT NULL)"
            "   AS feedback_avg,"
            " (SELECT COUNT(*) FROM event_feedback f"
            "   WHERE f.event_id=e.event_id AND f.rating IS NOT NULL)"
            "   AS feedback_count"
            " FROM events e WHERE e.guild_id=? AND e.status!='deleted' ")
        data["recent_events"] = await self._ops_all(
            event_sql + "AND COALESCE(e.starts_at,e.created_at)<=?"
            " ORDER BY COALESCE(e.starts_at,e.created_at) DESC LIMIT 5",
            (guild_id, now.isoformat()))
        data["next_event"] = await self._ops_one(
            event_sql + "AND COALESCE(e.starts_at,e.created_at)>?"
            " AND e.status='published'"
            " ORDER BY COALESCE(e.starts_at,e.created_at) ASC LIMIT 1",
            (guild_id, now.isoformat()))

        row = await self._ops_one(
            "SELECT"
            " SUM(status='open') AS open_count,"
            " SUM(status='pending_review') AS pending_count,"
            " SUM(status='closed' AND closed_at>=?) AS closed_30d,"
            " SUM(status='declined' AND closed_at>=?) AS declined_30d"
            " FROM tickets WHERE guild_id=?",
            (since30, since30, guild_id))
        data["tickets_open"] = int(row["open_count"] or 0) if row else 0
        data["tickets_pending"] = int(row["pending_count"] or 0) if row else 0
        data["tickets_closed_30d"] = int(row["closed_30d"] or 0) if row else 0
        data["tickets_declined_30d"] = (
            int(row["declined_30d"] or 0) if row else 0)

        def _hours_between(a, b):
            try:
                start = datetime.fromisoformat(a)
                end = datetime.fromisoformat(b)
            except (TypeError, ValueError):
                return None
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            return (end - start).total_seconds() / 3600.0

        closed = await self._ops_all(
            "SELECT created_at, closed_at, first_staff_reply_at FROM tickets"
            " WHERE guild_id=? AND status='closed' AND closed_at>=?",
            (guild_id, since30))
        close_hours = [h for h in (_hours_between(r["created_at"],
                                                  r["closed_at"])
                                   for r in closed) if h is not None]
        data["avg_close_hours"] = (
            sum(close_hours) / len(close_hours) if close_hours else None)
        responded = await self._ops_all(
            "SELECT created_at, first_staff_reply_at FROM tickets"
            " WHERE guild_id=? AND first_staff_reply_at IS NOT NULL"
            " AND created_at>=?", (guild_id, since30))
        resp_hours = [h for h in (_hours_between(
            r["created_at"], r["first_staff_reply_at"]) for r in responded)
            if h is not None]
        data["avg_first_response_hours"] = (
            sum(resp_hours) / len(resp_hours) if resp_hours else None)

        ratings = await self.list_ratings(guild_id)
        data["satisfaction_count"] = len(ratings)
        data["satisfaction_avg"] = (
            sum(r["rating"] for r in ratings) / len(ratings)
            if ratings else None)

        row = await self._ops_one(
            "SELECT SUM(status IN ('todo','doing')) AS open_count,"
            " SUM(status IN ('todo','doing') AND deadline IS NOT NULL"
            "     AND deadline<?) AS overdue_count"
            " FROM club_tasks WHERE guild_id=?",
            (now.isoformat(), guild_id))
        data["tasks_open"] = int(row["open_count"] or 0) if row else 0
        data["tasks_overdue"] = int(row["overdue_count"] or 0) if row else 0

        row = await self._ops_one(
            "SELECT COALESCE(SUM(CASE WHEN kind='income' THEN amount_paisa"
            " ELSE -amount_paisa END),0) AS balance FROM budget_entries"
            " WHERE guild_id=? AND voided_by_id IS NULL", (guild_id,))
        data["budget_balance_paisa"] = int(row["balance"] or 0) if row else 0

        # Inactive: known profile, joined long enough ago, and no signal
        # of activity on record (interests, RSVP, check-in, task, ticket).
        joined_before = (now - timedelta(days=inactive_days)).isoformat()
        data["inactive_members"] = await self._ops_all(
            "SELECT p.user_id, p.user_name, p.joined_at"
            " FROM member_profiles p WHERE p.guild_id=?"
            " AND p.joined_at IS NOT NULL AND p.joined_at<=?"
            " AND NOT EXISTS (SELECT 1 FROM member_interests i"
            "   WHERE i.guild_id=p.guild_id AND i.user_id=p.user_id)"
            " AND NOT EXISTS (SELECT 1 FROM event_rsvps r"
            "   JOIN events e ON e.event_id=r.event_id"
            "   WHERE e.guild_id=p.guild_id AND r.user_id=p.user_id)"
            " AND NOT EXISTS (SELECT 1 FROM event_attendance a"
            "   JOIN events e ON e.event_id=a.event_id"
            "   WHERE e.guild_id=p.guild_id AND a.user_id=p.user_id)"
            " AND NOT EXISTS (SELECT 1 FROM club_tasks t"
            "   WHERE t.guild_id=p.guild_id AND t.assignee_id=p.user_id)"
            " AND NOT EXISTS (SELECT 1 FROM tickets tk"
            "   WHERE tk.guild_id=p.guild_id AND tk.requester_id=p.user_id)"
            " ORDER BY p.joined_at ASC LIMIT ?",
            (guild_id, joined_before, int(inactive_limit)))
        return data
