"""Unit tests for Phase 1 anti-spam (fakes only; no live Discord)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from clubhub.cogs.antispam_cog import (
    AntiSpamCog,
    RaidDetector,
    count_mentions,
    is_new_account,
    match_scam,
    timeout_for_offense,
)
from clubhub.config import AntiSpamConfig, AppConfig, load_config
from clubhub.database import DatabaseManager

ALLOWED = AntiSpamConfig().allowed_domains


def scam(content, **kw):
    kw.setdefault("allowed_domains", ALLOWED)
    return match_scam(content, **kw)


# -- scam pattern matching ---------------------------------------------------

@pytest.mark.parametrize("content", [
    "FREE NITRO claim here https://discord-nitro.com/claim",
    "MrBeast is giving away $10,000 crypto! https://mrbeast-giveaway.xyz/win",
    "double your bitcoin, send 0.1 btc get back 0.2 https://btc-double.example.com",
    "free steam gift cards https://steamcommunity.ru/gift",
    "claim your prize now https://totally-legit-prizes.click/x",
    "nitro giveaway!! discord.gg/freestuff",
    "check this https://dlscord.com/login",
])
def test_scam_true_positives(content):
    assert scam(content) is not None


@pytest.mark.parametrize("content", [
    "MrBeast uploaded a new video https://youtube.com/watch?v=abc",
    "Our repo is at https://github.com/Raad0-0/clubhub-bot",
    "Event registration form: https://forms.gle/abc123 see you there!",
    "join our discord discord.gg/uiiuappforum",
    "I wish I had free nitro lol",
    "Workshop slides https://drive.google.com/file/d/xyz",
    "MrBeast giveaway videos are always scams, stay safe everyone",
    "Meeting notes https://docs.google.com/document/d/abc",
    "Photos from the fest https://facebook.com/uiiuappforum/posts/1",
])
def test_scam_false_positives(content):
    assert scam(content) is None


def test_scam_extra_pattern_and_blocked_domain():
    assert scam("hello https://example.com", extra_patterns=[r"hello"]) is not None
    assert scam("hi https://bad.example.com", blocked_domains=["bad.example.com"])
    assert scam("hi https://sub.bad.example.com", blocked_domains=["bad.example.com"])
    # Invalid regex in config must not crash matching.
    assert scam("hi https://example.com", extra_patterns=["("]) is None


# -- mentions / new accounts ---------------------------------------------------

def _msg(mentions=0, role_mentions=0, everyone=False):
    return SimpleNamespace(
        mentions=[SimpleNamespace(id=i) for i in range(mentions)],
        role_mentions=[SimpleNamespace(id=100 + i) for i in range(role_mentions)],
        mention_everyone=everyone,
    )


def test_count_mentions():
    assert count_mentions(_msg(3, 2)) == 5
    assert count_mentions(_msg(0, 0, everyone=True)) == 10
    dup = SimpleNamespace(mentions=[SimpleNamespace(id=1)] * 4,
                          role_mentions=[], mention_everyone=False)
    assert count_mentions(dup) == 1


def test_is_new_account():
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    young = SimpleNamespace(created_at=now - timedelta(days=2))
    old = SimpleNamespace(created_at=now - timedelta(days=90))
    assert is_new_account(young, 7, now=now) is True
    assert is_new_account(old, 7, now=now) is False


# -- escalation + raid window ---------------------------------------------------

def test_timeout_escalation():
    assert timeout_for_offense(1, [10, 60, 1440]) is None
    assert timeout_for_offense(2, [10, 60, 1440]) == 10
    assert timeout_for_offense(3, [10, 60, 1440]) == 60
    assert timeout_for_offense(9, [10, 60, 1440]) == 1440


def test_raid_detector_window():
    det = RaidDetector(join_limit=3, window_seconds=60)
    t0 = datetime(2026, 12, 16, tzinfo=timezone.utc)
    assert det.record_join(t0) is False
    assert det.record_join(t0 + timedelta(seconds=10)) is False
    assert det.record_join(t0 + timedelta(seconds=20)) is True
    # Old joins fall out of the window.
    det2 = RaidDetector(join_limit=3, window_seconds=60)
    det2.record_join(t0)
    det2.record_join(t0 + timedelta(seconds=30))
    assert det2.record_join(t0 + timedelta(seconds=120)) is False
    assert det2.recent_joins == 1


# -- config ----------------------------------------------------------------------

def test_antispam_config_defaults_and_override(tmp_path):
    cfg = load_config(config_path=tmp_path / "nonexistent.yaml")
    assert cfg.anti_spam.enabled is True
    assert cfg.anti_spam.exempt_roles == ["Committee"]
    assert cfg.anti_spam.mention_limit == 5

    custom = tmp_path / "config.yaml"
    custom.write_text("anti_spam:\n  enabled: false\n  mention_limit: 9\n")
    cfg2 = load_config(config_path=custom)
    assert cfg2.anti_spam.enabled is False
    assert cfg2.anti_spam.mention_limit == 9
    assert cfg2.anti_spam.raid_join_limit == 8  # untouched default


# -- exemption / moderation gate ---------------------------------------------------

def _cog():
    bot = MagicMock()
    bot.config = AppConfig(discord_token="x")
    cog = AntiSpamCog.__new__(AntiSpamCog)
    cog.bot = bot
    cog.config = bot.config
    cog.db = bot.db
    cog.cfg = bot.config.anti_spam
    cog._raid_detectors = {}
    cog._raid_state = {}
    return cog


def _member(role_names=(), administrator=False, bot=False):
    member = MagicMock(spec=discord.Member)
    member.bot = bot
    member.guild_permissions.administrator = administrator
    member.roles = [SimpleNamespace(name=n, id=1000 + i)
                    for i, n in enumerate(role_names)]
    return member


def test_exemption():
    cog = _cog()
    assert cog.is_exempt(_member(["Committee"])) is True
    assert cog.is_exempt(_member(["Admin"])) is True
    assert cog.is_exempt(_member([], administrator=True)) is True
    assert cog.is_exempt(_member(["Members"])) is False
    assert cog.is_exempt(_member([], bot=True)) is True


def test_can_moderate_admin_core_only():
    cog = _cog()
    assert cog.can_moderate(_member(["Core Committee"])) is True
    assert cog.can_moderate(_member(["Admin"])) is True
    assert cog.can_moderate(_member(["Committee"])) is False
    assert cog.can_moderate(_member(["Members"])) is False


# -- offense flow + DB decay --------------------------------------------------------

@pytest.mark.asyncio
async def test_offense_db_decay_and_clear(tmp_path):
    db = DatabaseManager(db_path=str(tmp_path / "t.db"))
    await db.connect()
    try:
        assert await db.record_spam_offense(1, 42, "spammer", "scam", "x") == 1
        assert await db.record_spam_offense(1, 42, "spammer", "scam", "y") == 2
        assert await db.count_spam_offenses(1, 42, decay_days=30) == 2
        assert await db.count_spam_offenses(1, 42, decay_days=0) == 0
        rows = await db.get_recent_spam_offenses(1, 42)
        assert len(rows) == 2 and rows[0]["detail"] == "y"
        assert await db.clear_spam_offenses(1, 42) == 2
        assert await db.count_spam_offenses(1, 42) == 0
        # Ban alert round-trip + double-resolve guard
        await db.save_spam_ban_alert(999, 1, 42)
        assert (await db.get_spam_ban_alert(999))["user_id"] == 42
        assert await db.resolve_spam_ban_alert(999, 7) is True
        assert await db.resolve_spam_ban_alert(999, 8) is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_on_message_deletes_scam_and_escalates():
    cog = _cog()
    cog.db.record_spam_offense = AsyncMock(side_effect=[1, 3])
    cog._log = AsyncMock(return_value=SimpleNamespace(id=555))
    cog.db.save_spam_ban_alert = AsyncMock()

    member = _member(["Members"])
    member.id = 42
    member.mention = "<@42>"
    member.timeout = AsyncMock()
    member.send = AsyncMock()
    member.created_at = datetime.now(timezone.utc) - timedelta(days=90)

    guild = MagicMock()
    guild.id = 1
    guild.name = "Test"
    message = MagicMock()
    message.author = member
    message.guild = guild
    message.content = "FREE NITRO https://discord-nitro.com/x"
    message.delete = AsyncMock()
    message.channel.mention = "#general"

    await cog.on_message(message)
    message.delete.assert_awaited_once()
    member.timeout.assert_not_awaited()  # offense 1: delete only

    await cog.on_message(message)  # offense 3: timeout + ban alert
    member.timeout.assert_awaited_once()
    assert cog._log.await_count == 2
    cog.db.save_spam_ban_alert.assert_awaited_once_with(555, 1, 42)


@pytest.mark.asyncio
async def test_on_message_ignores_exempt_and_bots():
    cog = _cog()
    cog.db.record_spam_offense = AsyncMock()
    for author in (_member(["Committee"]), _member([], bot=True)):
        message = MagicMock()
        message.author = author
        message.guild = MagicMock()
        message.content = "FREE NITRO https://discord-nitro.com/x"
        message.delete = AsyncMock()
        await cog.on_message(message)
        message.delete.assert_not_awaited()
    cog.db.record_spam_offense.assert_not_awaited()
