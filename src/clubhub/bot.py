"""ClubHub Bot subclass and lifecycle coordinator."""

from __future__ import annotations

import difflib
import logging
from typing import Optional
import discord
from discord.ext import commands

from clubhub.config import AppConfig
from clubhub.database import DatabaseManager
from clubhub.services.sheets import GoogleSheetsService

logger = logging.getLogger("clubhub.bot")


class ClubHubBot(commands.Bot):
    """Main bot client for ClubHub."""

    def __init__(self, config: AppConfig):
        self.config = config
        self.db = DatabaseManager(
            db_path=config.database_path,
            one_ticket_per_member=config.tickets.one_ticket_per_member,
        )
        self.sheets = GoogleSheetsService(config=config.sheets_reporting, db=self.db)

        intents = discord.Intents.default()
        intents.guilds = True
        intents.voice_states = True
        intents.members = config.intents.members
        intents.message_content = config.intents.message_content

        super().__init__(
            command_prefix=commands.when_mentioned_or(config.community.prefix),
            intents=intents,
            help_command=commands.DefaultHelpCommand(),
        )

    async def setup_hook(self) -> None:
        """Run initialization tasks before gateway connection."""
        logger.info("Initializing database connection...")
        await self.db.connect()

        # Load extension cogs
        initial_extensions = [
            "clubhub.cogs.ticket_cog",
            "clubhub.cogs.events_cog",
            "clubhub.cogs.community_cog",
            "clubhub.cogs.admin_cog",
            "clubhub.cogs.antispam_cog",
            "clubhub.cogs.onboarding_cog",
            "clubhub.cogs.operations_cog",
            "clubhub.cogs.support_cog",
        ]

        for ext in initial_extensions:
            try:
                await self.load_extension(ext)
                logger.info(f"Loaded extension: {ext}")
            except Exception as e:
                logger.error(f"Failed to load extension {ext}: {e}", exc_info=True)

        # Register persistent views so interactive buttons survive restarts (Section 17)
        from clubhub.cogs.ticket_views import (
            LegacyTicketEntryView,
            TicketControlView,
            TicketEntryView,
            TicketReviewView,
            TicketWarningView,
        )
        from clubhub.cogs.events_cog import (
            EventCreateLaunchView,
            EventFeedbackView,
            EventQuestionNotifyView,
            EventRsvpView,
        )

        from clubhub.cogs.antispam_cog import AntiSpamBanView

        ticket_cog = self.get_cog("Tickets")
        events_cog = self.get_cog("Events")

        self.add_view(TicketEntryView(ticket_cog))  # type: ignore
        self.add_view(LegacyTicketEntryView(ticket_cog))  # type: ignore
        self.add_view(TicketReviewView(ticket_cog))  # type: ignore
        self.add_view(TicketControlView(ticket_cog))  # type: ignore
        self.add_view(TicketWarningView(ticket_cog))  # type: ignore
        self.add_view(EventRsvpView(events_cog))  # type: ignore
        self.add_view(EventQuestionNotifyView(events_cog))  # type: ignore
        self.add_view(EventCreateLaunchView(events_cog))  # type: ignore
        self.add_view(EventFeedbackView(events_cog))  # type: ignore
        antispam_cog = self.get_cog("AntiSpam")
        if antispam_cog is not None:
            self.add_view(AntiSpamBanView(antispam_cog))  # type: ignore

        from clubhub.cogs.onboarding_cog import (
            InterestPickerView,
            LegacyOnboardingPanelView,
            OnboardingPanelView,
            TeamPanelView,
        )

        onboarding_cog = self.get_cog("Onboarding")
        if onboarding_cog is not None:
            self.add_view(InterestPickerView(onboarding_cog))  # type: ignore
            self.add_view(OnboardingPanelView(onboarding_cog))  # type: ignore
            self.add_view(TeamPanelView(onboarding_cog))  # type: ignore
            # Pre-split combined panels keep working until re-posted.
            self.add_view(LegacyOnboardingPanelView(onboarding_cog))  # type: ignore

        from clubhub.cogs.operations_cog import (
            AnnouncementView,
            MeetingView,
            PollView,
            TaskView,
        )

        operations_cog = self.get_cog("Operations")
        if operations_cog is not None:
            self.add_view(MeetingView(operations_cog))  # type: ignore
            self.add_view(TaskView(operations_cog))  # type: ignore
            self.add_view(PollView(operations_cog))  # type: ignore
            self.add_view(AnnouncementView(operations_cog))  # type: ignore

        from clubhub.cogs.support_cog import SatisfactionView

        support_cog = self.get_cog("Support")
        if support_cog is not None:
            self.add_view(SatisfactionView(support_cog))  # type: ignore

        logger.info("Persistent views successfully registered.")

    async def on_command_error(self, ctx, error) -> None:
        """Never fail silently: unknown commands and bad arguments get a
        reply with usage/suggestion (live-test bug: !poll / !budget_expense
        vanished without a word)."""
        if isinstance(error, commands.CommandInvokeError):
            error = error.original
        prefix = self.config.community.prefix
        try:
            if isinstance(error, commands.CommandNotFound):
                invoked = (ctx.invoked_with or "").lower()
                names = sorted({
                    name for cmd in self.walk_commands()
                    for name in [cmd.qualified_name, *cmd.aliases]})
                close = difflib.get_close_matches(invoked, names, n=3,
                                                  cutoff=0.5)
                hint = ""
                if close:
                    hint = " Did you mean " + ", ".join(
                        f"`{prefix}{name}`" for name in close) + "?"
                await ctx.send(
                    f"⚠️ Unknown command `{prefix}{invoked}`.{hint} "
                    f"Try `{prefix}help`.")
            elif isinstance(error, (commands.MissingRequiredArgument,
                                    commands.BadArgument,
                                    commands.TooManyArguments)):
                cmd = ctx.command
                usage = ""
                if cmd is not None:
                    usage = f" Usage: `{prefix}{cmd.qualified_name} " \
                            f"{cmd.signature}`".rstrip()
                    help_text = (cmd.help or "").strip().splitlines()
                    if help_text:
                        usage += f"\n{help_text[0]}"
                await ctx.send(f"⚠️ {error}.{usage}")
            elif isinstance(error, commands.CheckFailure):
                await ctx.send("⛔ You don't have permission for that command.")
            elif isinstance(error, commands.CommandOnCooldown):
                await ctx.send(
                    f"⏳ Slow down — try again in {error.retry_after:.0f}s.")
            else:
                logger.exception("Command error in %s", ctx.command,
                                 exc_info=error)
                await ctx.send(
                    "⚠️ Something went wrong running that command — "
                    "it has been logged.")
        except Exception:
            logger.exception("Failed to report command error")

    async def on_ready(self) -> None:
        """Event fired when bot is fully logged in and ready."""
        logger.info(f"Logged in as {self.user} (ID: {self.user.id if self.user else 'N/A'})")
        logger.info(f"Connected to {len(self.guilds)} guild(s).")

        # Perform startup reconciliation for active tickets
        from clubhub.cogs.antispam_cog import AntiSpamBanView

        ticket_cog = self.get_cog("Tickets")
        if ticket_cog and hasattr(ticket_cog, "reconcile_tickets_on_startup"):
            await ticket_cog.reconcile_tickets_on_startup()
            logger.info("Startup ticket reconciliation complete.")

    async def close(self) -> None:
        """Gracefully close bot and database connections."""
        logger.info("Shutting down ClubHub...")
        await self.db.close()
        await super().close()
