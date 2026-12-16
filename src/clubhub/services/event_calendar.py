"""Phase 3 event time parsing + calendar export (pure helpers, no Discord).

Event rows carry a human display string in ``event_time`` (usually with an
embedded Discord ``<t:unix:F>`` timestamp) and, since Phase 3, machine
readable ``starts_at``/``ends_at`` ISO strings. These helpers resolve the
real start/end and render .ics / Google Calendar exports in UTC.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import quote
from zoneinfo import ZoneInfo

_DISCORD_TS = re.compile(r"<t:(\d+)(?::[A-Za-z])?>")


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Asia/Dhaka")
    except Exception:
        return ZoneInfo("Asia/Dhaka")


def parse_event_start(
    event: Dict[str, Any], default_timezone: str = "Asia/Dhaka"
) -> Optional[datetime]:
    """Resolve an event's start as an aware UTC datetime, or None."""
    starts_at = event.get("starts_at")
    if starts_at:
        try:
            dt = datetime.fromisoformat(str(starts_at))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_tz(default_timezone))
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    display = str(event.get("event_time") or "")
    match = _DISCORD_TS.search(display)
    if match:
        return datetime.fromtimestamp(int(match.group(1)), tz=timezone.utc)
    # Last resort: strip markdown/timestamp tokens and let dateutil try.
    cleaned = _DISCORD_TS.sub("", display).replace("📅", "").replace("`", "")
    cleaned = " ".join(cleaned.split()).strip(" ()")
    if not cleaned:
        return None
    try:
        from dateutil import parser as dt_parser

        dt = dt_parser.parse(cleaned, fuzzy=False)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz(default_timezone))
    return dt.astimezone(timezone.utc)


def parse_event_end(
    event: Dict[str, Any],
    default_timezone: str = "Asia/Dhaka",
    default_duration_minutes: int = 120,
) -> Optional[datetime]:
    """Resolve end time; falls back to start + configured duration."""
    ends_at = event.get("ends_at")
    if ends_at:
        try:
            dt = datetime.fromisoformat(str(ends_at))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_tz(default_timezone))
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    start = parse_event_start(event, default_timezone)
    if start is None:
        return None
    return start + timedelta(minutes=max(1, default_duration_minutes))


def _ics_escape(text: str) -> str:
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _fold(line: str) -> str:
    """Fold a content line to <=75 octets per RFC 5545 (UTF-8 safe)."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts = []
    while raw:
        cut = 75 if not parts else 74  # continuation lines start with a space
        chunk = raw[:cut]
        while chunk and (chunk[-1] & 0xC0) == 0x80:
            chunk = chunk[:-1]
        # Avoid splitting a multi-byte sequence at the boundary.
        try:
            text = chunk.decode("utf-8")
        except UnicodeDecodeError:
            chunk = chunk[:-1]
            text = chunk.decode("utf-8", errors="ignore")
        parts.append(text)
        raw = raw[len(chunk):]
    return "\r\n ".join(parts)


def _utc_stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def build_ics(
    event: Dict[str, Any],
    default_timezone: str = "Asia/Dhaka",
    default_duration_minutes: int = 120,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Build an .ics document, or None if the start time is unparseable."""
    start = parse_event_start(event, default_timezone)
    if start is None:
        return None
    end = parse_event_end(event, default_timezone, default_duration_minutes)
    assert end is not None
    if end <= start:
        end = start + timedelta(minutes=max(1, default_duration_minutes))
    stamp = _utc_stamp(now or datetime.now(timezone.utc))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ClubHub//Events//EN",
        "BEGIN:VEVENT",
        f"UID:clubhub-event-{event.get('event_id')}@clubhub",
        f"DTSTAMP:{stamp}",
        f"DTSTART:{_utc_stamp(start)}",
        f"DTEND:{_utc_stamp(end)}",
        f"SUMMARY:{_ics_escape(event.get('title') or 'Club event')}",
        f"DESCRIPTION:{_ics_escape(event.get('description') or '')}",
        f"LOCATION:{_ics_escape(event.get('location') or '')}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def google_calendar_url(
    event: Dict[str, Any],
    default_timezone: str = "Asia/Dhaka",
    default_duration_minutes: int = 120,
) -> Optional[str]:
    """Google Calendar template URL, or None if start is unparseable."""
    start = parse_event_start(event, default_timezone)
    if start is None:
        return None
    end = parse_event_end(event, default_timezone, default_duration_minutes)
    assert end is not None
    if end <= start:
        end = start + timedelta(minutes=max(1, default_duration_minutes))
    params = {
        "action": "TEMPLATE",
        "text": str(event.get("title") or "Club event"),
        "dates": f"{_utc_stamp(start)}/{_utc_stamp(end)}",
        "details": str(event.get("description") or ""),
        "location": str(event.get("location") or ""),
    }
    query = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())
    return f"https://calendar.google.com/calendar/render?{query}"
