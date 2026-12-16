"""Configuration manager and schema validation for ClubHub."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union
import yaml
from dotenv import load_dotenv


@dataclass
class CommunityBranding:
    color: int = 0x5865F2
    accent_color: int = 0x57F287
    warning_color: int = 0xFEE75C
    error_color: int = 0xED4245


@dataclass
class CommunityConfig:
    name: str = "Community ClubHub"
    prefix: str = "!"
    branding: CommunityBranding = field(default_factory=CommunityBranding)


@dataclass
class RolesConfig:
    admin_roles: List[Union[str, int]] = field(default_factory=lambda: ["Administrator", "Admin"])
    organizer_roles: List[Union[str, int]] = field(
        default_factory=lambda: ["Event Management", "Organizer", "Committee"]
    )
    support_roles: List[Union[str, int]] = field(default_factory=lambda: ["Support Team", "Support"])
    private_concern_roles: List[Union[str, int]] = field(default_factory=lambda: ["Welfare Officer", "HR"])


@dataclass
class ChannelsConfig:
    welcome_channel: Union[str, int] = "welcome"
    events_channel: Union[str, int] = "events"
    event_qa_review_channel: Union[str, int] = "meeting-planning"
    bot_log_channel: Union[str, int] = "bot-log"
    support_panel_channel: Union[str, int] = "open-a-ticket"
    event_management_channel: Union[str, int] = "create-event"


@dataclass
class TicketCategoryConfig:
    key: str
    display_name: str
    description: str
    review_channel: Union[str, int]
    handling_roles: List[Union[str, int]]
    is_sensitive: bool = False
    emoji: Optional[str] = None
    button_style: Optional[str] = None


@dataclass
class TicketCleanupConfig:
    enabled: bool = True
    inactivity_timeout_minutes: int = 120
    warning_lead_time_minutes: int = 15
    restart_grace_period_minutes: int = 30
    check_interval_seconds: int = 60


@dataclass
class TicketPanelConfig:
    title: str = "COMMUNITY SUPPORT"
    description: str = "Need assistance or want to raise a concern?\nClick one of the buttons below to open a request directly."
    button_label: str = "Create Ticket"
    button_emoji: str = "📩"
    buttons_per_row: int = 4


@dataclass
class TicketsConfig:
    one_ticket_per_member: bool = True
    ticket_category_prefix: str = "ticket"
    create_category: bool = False
    create_voice_channel: bool = False
    parent_category: Optional[Union[str, int]] = None
    cleanup: TicketCleanupConfig = field(default_factory=TicketCleanupConfig)
    panel: TicketPanelConfig = field(default_factory=TicketPanelConfig)
    categories: Dict[str, TicketCategoryConfig] = field(default_factory=dict)


@dataclass
class SheetsConfig:
    enabled: bool = False
    spreadsheet_id: str = ""
    support_worksheet: str = "Ticket Register"
    sensitive_worksheet: str = "Sensitive Register"
    credentials_file: Optional[str] = None


@dataclass
class WelcomeConfig:
    enabled: bool = True
    rules_channel: Union[str, int] = "rules"
    guide_channel: Union[str, int] = "server-guide"
    announcements_channel: Union[str, int] = "announcements"
    message_template: str = (
        "Welcome to **{community_name}**, {member_mention}! 👋\n\n"
        "Please take a moment to review:\n"
        "• {rules_channel_mention} for our community guidelines\n"
        "• {guide_channel_mention} for getting started\n"
        "• {announcements_channel_mention} for current news\n\n"
        "Need help? Visit {support_panel_mention} to request assistance."
    )


@dataclass
class EventsConfig:
    """Phase 3 events-complete settings. All optional with safe defaults, so
    an old config.yaml with only the original three keys keeps working.
    ClubHub RSVP stays the source of truth; the native Discord Scheduled
    Event is a mirror that must never break publishing."""

    default_timezone: str = "Asia/Dhaka"
    allow_member_questions: bool = True
    # Pre-event DM reminders to Going RSVPs (24h and 1h before start).
    reminders_enabled: bool = True
    reminder_lead_times_minutes: List[int] = field(
        default_factory=lambda: [1440, 60]
    )
    remind_maybe_rsvps: bool = False
    # Native Discord Scheduled Events mirror (needs Manage Events).
    native_scheduled_events: bool = True
    default_duration_minutes: int = 120
    # Attendance check-in: tap-button and/or organizer code word.
    checkin_enabled: bool = True
    checkin_button_enabled: bool = True
    checkin_code_enabled: bool = True
    checkin_opens_minutes_before: int = 60
    checkin_closes_minutes_after_start: int = 180
    allow_late_checkin: bool = True
    late_after_minutes: int = 30
    # Post-event feedback: 1-5 rating + optional free text.
    feedback_enabled: bool = True
    feedback_window_days: int = 7
    # Comments shown to organizers without names (honester answers);
    # set False to attach names in the organizer summary.
    feedback_anonymous_comments: bool = True
    feedback_reminder_enabled: bool = False
    # Calendar export (.ics file + Google Calendar link).
    calendar_enabled: bool = True


@dataclass
class AntiSpamConfig:
    """Phase 1 anti-spam settings. Every field has a safe default, so an
    old config.yaml without an ``anti_spam:`` section keeps working."""

    enabled: bool = True
    # Roles never acted on (admin_roles are always exempt too).
    exempt_roles: List[Union[str, int]] = field(default_factory=lambda: ["Committee"])
    # Roles allowed to use the ban button / anti-spam admin commands
    # (admin_roles and Administrator permission also qualify).
    core_roles: List[Union[str, int]] = field(default_factory=lambda: ["Core Committee"])
    # Extra regexes (case-insensitive) appended to the built-in scam patterns.
    extra_scam_patterns: List[str] = field(default_factory=list)
    # Extra domains always treated as scam links.
    blocked_domains: List[str] = field(default_factory=list)
    # Domains never treated as scam links (legit club/event links).
    allowed_domains: List[str] = field(
        default_factory=lambda: [
            "github.com", "youtube.com", "youtu.be", "discord.com",
            "facebook.com", "fb.com", "docs.google.com",
            "drive.google.com", "forms.gle", "uiu.ac.bd",
        ]
    )
    # Mass-mention limits (unique user/role mentions + @everyone/@here).
    mention_limit: int = 5
    new_account_days: int = 7
    new_account_mention_limit: int = 3
    # Raid protection: this many joins inside the window triggers slowmode.
    raid_join_limit: int = 8
    raid_window_seconds: int = 60
    raid_slowmode_seconds: int = 10
    raid_duration_minutes: int = 10
    # Escalation: offense 1 = delete only, then timeouts from this list
    # (minutes, last value repeats). Ban-button alert from alert_threshold.
    timeout_minutes: List[int] = field(default_factory=lambda: [10, 60, 1440])
    alert_threshold: int = 3
    offense_decay_days: int = 30


DEFAULT_INTERESTS = [
    "App Dev", "Web Dev", "AI/ML", "Design", "UI/UX",
    "Competitive Programming", "Robotics", "Game Dev",
    "Cybersecurity", "Data Science",
]

DEFAULT_TEAM_ROLES = [
    "Culture & Content", "Media & Communication", "Public Relations",
    "Student Development & Innovation Unit", "Photography", "Graphics",
]


@dataclass
class OnboardingConfig:
    """Phase 2 welcome & interests. All optional with safe defaults, so an
    old config.yaml without an ``onboarding:`` section keeps working.
    Joining = general member (auto-role, no approval); onboarding is a
    friendly interest picker whose data feeds event planning."""

    enabled: bool = True
    # Auto-assigned to everyone on join. Missing role = log, never crash.
    general_member_role: Union[str, int] = "Members"
    # Interest picker options (select menu; keep <= 25, ideally <= 10).
    interests: List[str] = field(default_factory=lambda: list(DEFAULT_INTERESTS))
    # interest -> role name/id assigned when the interest is picked, IF the
    # role exists in the guild (nothing is created automatically). Default:
    # a role named exactly like the interest. Set to {} to disable roles.
    interest_roles: Dict[str, Union[str, int]] = field(
        default_factory=lambda: {name: name for name in DEFAULT_INTERESTS}
    )
    # Who may self-assign team roles / view interest analytics.
    committee_role: Union[str, int] = "Committee"
    core_roles: List[Union[str, int]] = field(default_factory=lambda: ["Core Committee"])
    # Team/department roles Committee members may toggle on themselves.
    # Admin/HR/Core Committee/Committee/Club-Bot are hard-denied in code
    # even if listed here; Support/Event Management are denied unless
    # explicitly listed in privileged_team_roles_allowed (they grant
    # private-channel access). Alu Devs (alumni) is not a default.
    team_roles: List[Union[str, int]] = field(
        default_factory=lambda: list(DEFAULT_TEAM_ROLES)
    )
    privileged_team_roles_allowed: List[Union[str, int]] = field(default_factory=list)
    # Birthday (opt-in, month/day only) + join-anniversary announcements.
    celebrations_enabled: bool = True
    celebration_channel: Union[str, int] = "announcements"
    timezone: str = "Asia/Dhaka"


DEFAULT_BUDGET_CATEGORIES = [
    "Event", "Equipment", "Food", "Transport", "Printing",
    "Sponsorship", "Membership", "Other",
]


@dataclass
class OperationsConfig:
    """Phase 4 club operations: meetings, tasks, polls/elections,
    announcement approval, budget, booking, resources. All optional
    with safe defaults; old config.yaml without the section works."""

    enabled: bool = True
    committee_role: Union[str, int] = "Committee"
    core_roles: List[Union[str, int]] = field(default_factory=lambda: ["Core Committee"])
    timezone: str = "Asia/Dhaka"
    # Meetings: minutes/action items posted here (Committee category).
    meeting_notes_channel: Union[str, int] = "meeting-notes"
    # Tasks: daily overdue DM nudge (once per task per day, DB-claimed).
    task_overdue_nudge_enabled: bool = True
    task_summary_channel: Optional[Union[str, int]] = None
    # Polls/elections.
    election_eligible_role: Union[str, int] = "Committee"
    election_allow_vote_change: bool = True
    poll_allow_vote_change: bool = True
    # Announcement approval: OPTIONAL and off by default (Raad, Phase 5):
    # Core/HR/Event Management post directly and @everyone is controlled
    # by Discord role permissions. Enable only if draft review is wanted.
    announcement_approval_enabled: bool = False
    announcement_approval_channel: Union[str, int] = "announcement-approval"
    announcement_default_target: Union[str, int] = "announcements"
    # Any Core member may approve, including their own draft by default;
    # set False to require a second person.
    announcement_allow_self_approval: bool = True
    # Budget (BDT). View: Core+Admin. Add: Committee. Void: Core/Admin.
    budget_categories: List[str] = field(
        default_factory=lambda: list(DEFAULT_BUDGET_CATEGORIES)
    )
    # Booking reminder lead time.
    booking_reminder_minutes: int = 60


@dataclass
class SupportConfig:
    """Phase 5 support upgrades + committee dashboard: ticket transcripts,
    satisfaction ratings, unanswered-ticket escalation, !dashboard.
    All optional with safe defaults; old config.yaml without the
    ``support:`` section works unchanged."""

    enabled: bool = True
    committee_role: Union[str, int] = "Committee"
    core_roles: List[Union[str, int]] = field(default_factory=lambda: ["Core Committee"])
    timezone: str = "Asia/Dhaka"
    # Transcripts: plain-text file posted on closure. Sensitive tickets
    # go ONLY to the private (HR) archive, never the general archive.
    transcripts_enabled: bool = True
    archive_channel: Union[str, int] = "ticket-archive"
    private_archive_channel: Union[str, int] = "private-ticket-archive"
    transcript_max_messages: int = 1000
    # 0 = keep forever. If > 0, archive messages older than this are
    # deleted and the stored transcript text is purged by the worker.
    transcript_retention_days: int = 0
    # Satisfaction: DM the requester on close, 1-5 stars + comment.
    satisfaction_enabled: bool = True
    satisfaction_window_days: int = 7
    # Escalation: unanswered pending/open tickets ping the handling
    # role in the review channel, then re-ping at the repeat interval.
    escalation_enabled: bool = True
    escalation_threshold_hours: float = 12.0
    escalation_repeat_hours: float = 24.0
    escalation_check_minutes: int = 15
    escalation_ping_role: bool = True
    # Dashboard (!dashboard, Committee/Core/Admin).
    dashboard_enabled: bool = True
    # "Inactive" = joined at least this many days ago with no interests,
    # RSVP/check-in, task, or ticket activity on record (see cog).
    dashboard_inactive_days: int = 60
    dashboard_inactive_limit: int = 10


@dataclass
class IntentsConfig:
    members: bool = True
    message_content: bool = True


@dataclass
class AppConfig:
    discord_token: str
    database_path: str = "clubhub.db"
    log_level: str = "INFO"
    intents: IntentsConfig = field(default_factory=IntentsConfig)
    community: CommunityConfig = field(default_factory=CommunityConfig)
    roles: RolesConfig = field(default_factory=RolesConfig)
    channels: ChannelsConfig = field(default_factory=ChannelsConfig)
    tickets: TicketsConfig = field(default_factory=TicketsConfig)
    sheets_reporting: SheetsConfig = field(default_factory=SheetsConfig)
    welcome: WelcomeConfig = field(default_factory=WelcomeConfig)
    events: EventsConfig = field(default_factory=EventsConfig)
    anti_spam: AntiSpamConfig = field(default_factory=AntiSpamConfig)
    onboarding: OnboardingConfig = field(default_factory=OnboardingConfig)
    operations: OperationsConfig = field(default_factory=OperationsConfig)
    support: SupportConfig = field(default_factory=SupportConfig)

    def validate(self) -> None:
        """Validate startup configuration integrity according to proposal specifications."""
        if not self.discord_token:
            raise ValueError("DISCORD_TOKEN must be specified in the environment or .env file.")

        if not self.tickets.categories:
            raise ValueError("At least one ticket category must be configured in tickets.categories.")

        cleanup = self.tickets.cleanup
        if cleanup.enabled:
            if cleanup.inactivity_timeout_minutes <= 0:
                raise ValueError("inactivity_timeout_minutes must be greater than 0.")
            if cleanup.warning_lead_time_minutes <= 0:
                raise ValueError("warning_lead_time_minutes must be greater than 0.")
            if cleanup.warning_lead_time_minutes >= cleanup.inactivity_timeout_minutes:
                raise ValueError(
                    f"warning_lead_time_minutes ({cleanup.warning_lead_time_minutes}) must be less than "
                    f"inactivity_timeout_minutes ({cleanup.inactivity_timeout_minutes})."
                )

        spam = self.anti_spam
        if spam.enabled:
            if spam.mention_limit < 1 or spam.new_account_mention_limit < 1:
                raise ValueError("anti_spam mention limits must be at least 1.")
            if spam.raid_join_limit < 2 or spam.raid_window_seconds <= 0:
                raise ValueError("anti_spam raid_join_limit must be >= 2 and raid_window_seconds > 0.")
            if not spam.timeout_minutes or any(m <= 0 for m in spam.timeout_minutes):
                raise ValueError("anti_spam timeout_minutes must be positive minutes.")

        ob = self.onboarding
        if ob.enabled:
            interests = [str(i).strip() for i in ob.interests if str(i).strip()]
            if not interests:
                raise ValueError("onboarding.interests must contain at least one interest.")
            if len(interests) > 25:
                raise ValueError("onboarding.interests is a select menu: max 25 options.")
            if len({i.lower() for i in interests}) != len(interests):
                raise ValueError("onboarding.interests must not contain duplicates.")
            try:
                from zoneinfo import ZoneInfo

                ZoneInfo(ob.timezone)
            except Exception:
                raise ValueError(f"onboarding.timezone '{ob.timezone}' is not a valid IANA timezone.")

        ev = self.events
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(ev.default_timezone)
        except Exception:
            raise ValueError(
                f"events.default_timezone '{ev.default_timezone}' is not a valid IANA timezone."
            )
        if any(m <= 0 for m in ev.reminder_lead_times_minutes):
            raise ValueError("events.reminder_lead_times_minutes must be positive minutes.")
        if ev.default_duration_minutes <= 0:
            raise ValueError("events.default_duration_minutes must be greater than 0.")
        if ev.checkin_opens_minutes_before < 0 or ev.checkin_closes_minutes_after_start <= 0:
            raise ValueError("events check-in window values are invalid.")
        if ev.feedback_window_days <= 0:
            raise ValueError("events.feedback_window_days must be greater than 0.")

        ops = self.operations
        if ops.enabled:
            try:
                from zoneinfo import ZoneInfo

                ZoneInfo(ops.timezone)
            except Exception:
                raise ValueError(
                    f"operations.timezone '{ops.timezone}' is not a valid IANA timezone."
                )
            if ops.booking_reminder_minutes < 0:
                raise ValueError("operations.booking_reminder_minutes must be >= 0.")
            if not [c for c in ops.budget_categories if str(c).strip()]:
                raise ValueError("operations.budget_categories must not be empty.")

        sup = self.support
        if sup.enabled:
            try:
                from zoneinfo import ZoneInfo

                ZoneInfo(sup.timezone)
            except Exception:
                raise ValueError(
                    f"support.timezone '{sup.timezone}' is not a valid IANA timezone."
                )
            if sup.transcript_max_messages < 1:
                raise ValueError("support.transcript_max_messages must be at least 1.")
            if sup.transcript_retention_days < 0:
                raise ValueError("support.transcript_retention_days must be >= 0.")
            if sup.satisfaction_window_days <= 0:
                raise ValueError("support.satisfaction_window_days must be > 0.")
            if sup.escalation_threshold_hours <= 0 or sup.escalation_repeat_hours <= 0:
                raise ValueError("support escalation hours must be > 0.")
            if sup.escalation_check_minutes < 1:
                raise ValueError("support.escalation_check_minutes must be at least 1.")
            if sup.dashboard_inactive_days < 0 or sup.dashboard_inactive_limit < 1:
                raise ValueError("support dashboard inactive settings are invalid.")

        if self.sheets_reporting.enabled:
            if not self.sheets_reporting.spreadsheet_id:
                raise ValueError("spreadsheet_id must be provided when sheets_reporting is enabled.")


def _parse_env_config_yaml(text: str) -> Dict[str, Any]:
    """Parse CLUBHUB_CONFIG_YAML. Errors never echo config contents."""
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = (
            f" at line {mark.line + 1}, column {mark.column + 1}"
            if mark is not None
            else ""
        )
        raise ValueError(
            f"CLUBHUB_CONFIG_YAML contains invalid YAML{where}. "
            "Fix the environment variable; refusing to fall back to file/example defaults."
        ) from None
    if not isinstance(parsed, dict):
        raise ValueError(
            "CLUBHUB_CONFIG_YAML must be a YAML mapping (the full config.yaml "
            "contents). Refusing to fall back to file/example defaults."
        )
    return parsed


def load_config(config_path: Union[str, Path] = "config.yaml", env_path: Optional[str] = None) -> AppConfig:
    """Load configuration and merge with environment variables.

    Precedence: a non-empty CLUBHUB_CONFIG_YAML environment variable (the full
    config YAML text, for hosts like Render where config.yaml is not in git)
    wins over the config file. When it is absent/empty, file behavior is
    unchanged. Invalid env YAML is a hard error, never a silent fallback.
    Config contents are never logged.
    """
    load_dotenv(dotenv_path=env_path)

    discord_token = os.getenv("DISCORD_TOKEN", "")
    database_path = os.getenv("DATABASE_PATH", "clubhub.db")
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    google_creds = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE")

    env_yaml = os.getenv("CLUBHUB_CONFIG_YAML", "")
    if env_yaml.strip():
        raw_cfg = _parse_env_config_yaml(env_yaml)
    else:
        path = Path(config_path)
        raw_cfg = {}
        if path.is_file():
            with open(path, "r", encoding="utf-8") as f:
                raw_cfg = yaml.safe_load(f) or {}

    # Community
    comm_data = raw_cfg.get("community", {})
    branding_data = comm_data.get("branding", {})
    branding = CommunityBranding(
        color=branding_data.get("color", 0x5865F2),
        accent_color=branding_data.get("accent_color", 0x57F287),
        warning_color=branding_data.get("warning_color", 0xFEE75C),
        error_color=branding_data.get("error_color", 0xED4245),
    )
    community = CommunityConfig(
        name=comm_data.get("name", "Community ClubHub"),
        prefix=comm_data.get("prefix", "!"),
        branding=branding,
    )

    # Roles
    roles_data = raw_cfg.get("roles", {})
    roles = RolesConfig(
        admin_roles=roles_data.get("admin_roles", ["Administrator", "Admin"]),
        organizer_roles=roles_data.get(
            "organizer_roles", ["Event Management", "Organizer", "Committee"]
        ),
        support_roles=roles_data.get("support_roles", ["Support Team", "Support"]),
        private_concern_roles=roles_data.get("private_concern_roles", ["Welfare Officer", "HR"]),
    )

    # Channels
    channels_data = raw_cfg.get("channels", {})
    channels = ChannelsConfig(
        welcome_channel=channels_data.get("welcome_channel", "welcome"),
        events_channel=channels_data.get("events_channel", "events"),
        event_qa_review_channel=channels_data.get("event_qa_review_channel", "meeting-planning"),
        bot_log_channel=channels_data.get("bot_log_channel", "bot-log"),
        support_panel_channel=channels_data.get("support_panel_channel", "open-a-ticket"),
        event_management_channel=channels_data.get(
            "event_management_channel",
            channels_data.get("event_creation_channel", "create-event"),
        ),
    )

    # Tickets
    tickets_data = raw_cfg.get("tickets", {})
    cleanup_data = tickets_data.get("cleanup", {})
    cleanup = TicketCleanupConfig(
        enabled=cleanup_data.get("enabled", True),
        inactivity_timeout_minutes=int(cleanup_data.get("inactivity_timeout_minutes", 120)),
        warning_lead_time_minutes=int(cleanup_data.get("warning_lead_time_minutes", 15)),
        restart_grace_period_minutes=int(cleanup_data.get("restart_grace_period_minutes", 30)),
        check_interval_seconds=int(cleanup_data.get("check_interval_seconds", 60)),
    )

    panel_data = tickets_data.get("panel", {})
    panel = TicketPanelConfig(
        title=panel_data.get("title", "COMMUNITY SUPPORT"),
        description=panel_data.get("description", "Need assistance or want to raise a concern?\nClick one of the buttons below to open a request directly."),
        button_label=panel_data.get("button_label", "Create Ticket"),
        button_emoji=panel_data.get("button_emoji", "📩"),
        buttons_per_row=int(panel_data.get("buttons_per_row", 4)),
    )

    # Categories
    categories: Dict[str, TicketCategoryConfig] = {}
    raw_cats = tickets_data.get("categories", {})
    if not raw_cats:
        # Default starter categories if none supplied in yaml
        categories["study_help"] = TicketCategoryConfig(
            key="study_help",
            display_name="Study Help",
            description="Academic guidance, study groups, coursework questions, and peer support",
            review_channel="support-review",
            handling_roles=["Support"],
            is_sensitive=False,
            emoji="📖",
            button_style="primary",
        )
        categories["membership_question"] = TicketCategoryConfig(
            key="membership_question",
            display_name="Membership Question",
            description="Questions regarding club membership, status, workshop or registration",
            review_channel="support-review",
            handling_roles=["Support"],
            is_sensitive=False,
            emoji="📋",
            button_style="secondary",
        )
        categories["project_help"] = TicketCategoryConfig(
            key="project_help",
            display_name="Project Help",
            description="Assistance with your current club projects or activities",
            review_channel="support-review",
            handling_roles=["Support"],
            is_sensitive=False,
            emoji="🛠️",
            button_style="success",
        )
        categories["private_concern"] = TicketCategoryConfig(
            key="private_concern",
            display_name="Complaint / Private Concern",
            description="Confidential complaints, sensitive interpersonal issues, welfare",
            review_channel="private-review",
            handling_roles=["HR"],
            is_sensitive=True,
            emoji="🔒",
            button_style="danger",
        )
    else:
        for cat_key, cat_val in raw_cats.items():
            categories[cat_key] = TicketCategoryConfig(
                key=cat_key,
                display_name=cat_val.get("display_name", cat_key),
                description=cat_val.get("description", ""),
                review_channel=cat_val.get("review_channel", "support-review"),
                handling_roles=cat_val.get("handling_roles", ["Support Team"]),
                is_sensitive=bool(cat_val.get("is_sensitive", False)),
                emoji=cat_val.get("emoji"),
                button_style=cat_val.get("button_style"),
            )

    tickets = TicketsConfig(
        one_ticket_per_member=tickets_data.get("one_ticket_per_member", True),
        ticket_category_prefix=tickets_data.get("ticket_category_prefix", "ticket"),
        create_category=bool(tickets_data.get("create_category", False)),
        create_voice_channel=bool(tickets_data.get("create_voice_channel", False)),
        parent_category=tickets_data.get("parent_category", None),
        cleanup=cleanup,
        panel=panel,
        categories=categories,
    )

    # Sheets
    sheets_data = raw_cfg.get("sheets_reporting", {})
    sheets = SheetsConfig(
        enabled=sheets_data.get("enabled", False),
        spreadsheet_id=sheets_data.get("spreadsheet_id", ""),
        support_worksheet=sheets_data.get("support_worksheet", "Ticket Register"),
        sensitive_worksheet=sheets_data.get("sensitive_worksheet", "Sensitive Register"),
        credentials_file=google_creds or sheets_data.get("credentials_file"),
    )

    # Welcome
    welcome_data = raw_cfg.get("welcome", {})
    welcome = WelcomeConfig(
        enabled=welcome_data.get("enabled", True),
        rules_channel=welcome_data.get("rules_channel", "rules"),
        guide_channel=welcome_data.get("guide_channel", "server-guide"),
        announcements_channel=welcome_data.get("announcements_channel", "announcements"),
        message_template=welcome_data.get(
            "message_template",
            WelcomeConfig.message_template,
        ),
    )

    # Events
    events_data = raw_cfg.get("events", {}) or {}
    _ev_defaults = EventsConfig()
    events = EventsConfig(
        default_timezone=str(
            events_data.get("default_timezone", _ev_defaults.default_timezone)
        ),
        allow_member_questions=bool(
            events_data.get("allow_member_questions", True)
        ),
        reminders_enabled=bool(
            events_data.get("reminders_enabled", _ev_defaults.reminders_enabled)
        ),
        reminder_lead_times_minutes=[
            int(m)
            for m in events_data.get(
                "reminder_lead_times_minutes",
                _ev_defaults.reminder_lead_times_minutes,
            )
        ],
        remind_maybe_rsvps=bool(
            events_data.get("remind_maybe_rsvps", _ev_defaults.remind_maybe_rsvps)
        ),
        native_scheduled_events=bool(
            events_data.get(
                "native_scheduled_events", _ev_defaults.native_scheduled_events
            )
        ),
        default_duration_minutes=int(
            events_data.get(
                "default_duration_minutes", _ev_defaults.default_duration_minutes
            )
        ),
        checkin_enabled=bool(
            events_data.get("checkin_enabled", _ev_defaults.checkin_enabled)
        ),
        checkin_button_enabled=bool(
            events_data.get(
                "checkin_button_enabled", _ev_defaults.checkin_button_enabled
            )
        ),
        checkin_code_enabled=bool(
            events_data.get(
                "checkin_code_enabled", _ev_defaults.checkin_code_enabled
            )
        ),
        checkin_opens_minutes_before=int(
            events_data.get(
                "checkin_opens_minutes_before",
                _ev_defaults.checkin_opens_minutes_before,
            )
        ),
        checkin_closes_minutes_after_start=int(
            events_data.get(
                "checkin_closes_minutes_after_start",
                _ev_defaults.checkin_closes_minutes_after_start,
            )
        ),
        allow_late_checkin=bool(
            events_data.get("allow_late_checkin", _ev_defaults.allow_late_checkin)
        ),
        late_after_minutes=int(
            events_data.get("late_after_minutes", _ev_defaults.late_after_minutes)
        ),
        feedback_enabled=bool(
            events_data.get("feedback_enabled", _ev_defaults.feedback_enabled)
        ),
        feedback_window_days=int(
            events_data.get("feedback_window_days", _ev_defaults.feedback_window_days)
        ),
        feedback_anonymous_comments=bool(
            events_data.get(
                "feedback_anonymous_comments",
                _ev_defaults.feedback_anonymous_comments,
            )
        ),
        feedback_reminder_enabled=bool(
            events_data.get(
                "feedback_reminder_enabled", _ev_defaults.feedback_reminder_enabled
            )
        ),
        calendar_enabled=bool(
            events_data.get("calendar_enabled", _ev_defaults.calendar_enabled)
        ),
    )

    # Anti-spam (all optional; defaults above apply when section absent)
    spam_data = raw_cfg.get("anti_spam", {}) or {}
    _spam_defaults = AntiSpamConfig()
    anti_spam = AntiSpamConfig(
        enabled=bool(spam_data.get("enabled", _spam_defaults.enabled)),
        exempt_roles=spam_data.get("exempt_roles", _spam_defaults.exempt_roles),
        core_roles=spam_data.get("core_roles", _spam_defaults.core_roles),
        extra_scam_patterns=list(spam_data.get("extra_scam_patterns", []) or []),
        blocked_domains=list(spam_data.get("blocked_domains", []) or []),
        allowed_domains=spam_data.get("allowed_domains", _spam_defaults.allowed_domains),
        mention_limit=int(spam_data.get("mention_limit", _spam_defaults.mention_limit)),
        new_account_days=int(spam_data.get("new_account_days", _spam_defaults.new_account_days)),
        new_account_mention_limit=int(
            spam_data.get("new_account_mention_limit", _spam_defaults.new_account_mention_limit)
        ),
        raid_join_limit=int(spam_data.get("raid_join_limit", _spam_defaults.raid_join_limit)),
        raid_window_seconds=int(spam_data.get("raid_window_seconds", _spam_defaults.raid_window_seconds)),
        raid_slowmode_seconds=int(
            spam_data.get("raid_slowmode_seconds", _spam_defaults.raid_slowmode_seconds)
        ),
        raid_duration_minutes=int(
            spam_data.get("raid_duration_minutes", _spam_defaults.raid_duration_minutes)
        ),
        timeout_minutes=[int(m) for m in spam_data.get("timeout_minutes", _spam_defaults.timeout_minutes)],
        alert_threshold=int(spam_data.get("alert_threshold", _spam_defaults.alert_threshold)),
        offense_decay_days=int(spam_data.get("offense_decay_days", _spam_defaults.offense_decay_days)),
    )

    # Onboarding (all optional; defaults above apply when section absent)
    ob_data = raw_cfg.get("onboarding", {}) or {}
    _ob_defaults = OnboardingConfig()
    _interests = ob_data.get("interests", _ob_defaults.interests)
    if "interest_roles" in ob_data:
        _interest_roles = dict(ob_data.get("interest_roles") or {})
    elif "interests" in ob_data:
        # Custom interest list: default each interest to a same-named role.
        _interest_roles = {str(name): str(name) for name in _interests}
    else:
        _interest_roles = dict(_ob_defaults.interest_roles)
    onboarding = OnboardingConfig(
        enabled=bool(ob_data.get("enabled", _ob_defaults.enabled)),
        general_member_role=ob_data.get("general_member_role", _ob_defaults.general_member_role),
        interests=[str(i) for i in _interests],
        interest_roles=_interest_roles,
        committee_role=ob_data.get("committee_role", _ob_defaults.committee_role),
        core_roles=ob_data.get("core_roles", _ob_defaults.core_roles),
        team_roles=ob_data.get("team_roles", _ob_defaults.team_roles),
        privileged_team_roles_allowed=list(
            ob_data.get("privileged_team_roles_allowed", []) or []
        ),
        celebrations_enabled=bool(
            ob_data.get("celebrations_enabled", _ob_defaults.celebrations_enabled)
        ),
        celebration_channel=ob_data.get(
            "celebration_channel", _ob_defaults.celebration_channel
        ),
        timezone=str(ob_data.get("timezone", _ob_defaults.timezone)),
    )

    # Operations (all optional; defaults above apply when absent)
    ops_data = raw_cfg.get("operations", {}) or {}
    _ops_defaults = OperationsConfig()
    operations = OperationsConfig(
        enabled=bool(ops_data.get("enabled", _ops_defaults.enabled)),
        committee_role=ops_data.get("committee_role", _ops_defaults.committee_role),
        core_roles=ops_data.get("core_roles", _ops_defaults.core_roles),
        timezone=str(ops_data.get("timezone", _ops_defaults.timezone)),
        meeting_notes_channel=ops_data.get(
            "meeting_notes_channel", _ops_defaults.meeting_notes_channel
        ),
        task_overdue_nudge_enabled=bool(
            ops_data.get(
                "task_overdue_nudge_enabled",
                _ops_defaults.task_overdue_nudge_enabled,
            )
        ),
        task_summary_channel=ops_data.get(
            "task_summary_channel", _ops_defaults.task_summary_channel
        ),
        election_eligible_role=ops_data.get(
            "election_eligible_role", _ops_defaults.election_eligible_role
        ),
        election_allow_vote_change=bool(
            ops_data.get(
                "election_allow_vote_change",
                _ops_defaults.election_allow_vote_change,
            )
        ),
        poll_allow_vote_change=bool(
            ops_data.get(
                "poll_allow_vote_change", _ops_defaults.poll_allow_vote_change
            )
        ),
        announcement_approval_enabled=bool(
            ops_data.get(
                "announcement_approval_enabled",
                _ops_defaults.announcement_approval_enabled,
            )
        ),
        announcement_approval_channel=ops_data.get(
            "announcement_approval_channel",
            _ops_defaults.announcement_approval_channel,
        ),
        announcement_default_target=ops_data.get(
            "announcement_default_target",
            _ops_defaults.announcement_default_target,
        ),
        announcement_allow_self_approval=bool(
            ops_data.get(
                "announcement_allow_self_approval",
                _ops_defaults.announcement_allow_self_approval,
            )
        ),
        budget_categories=[
            str(c)
            for c in ops_data.get(
                "budget_categories", _ops_defaults.budget_categories
            )
        ],
        booking_reminder_minutes=int(
            ops_data.get(
                "booking_reminder_minutes", _ops_defaults.booking_reminder_minutes
            )
        ),
    )

    # Support (all optional; defaults above apply when absent)
    sup_data = raw_cfg.get("support", {}) or {}
    _sup_defaults = SupportConfig()
    support = SupportConfig(
        enabled=bool(sup_data.get("enabled", _sup_defaults.enabled)),
        committee_role=sup_data.get("committee_role", _sup_defaults.committee_role),
        core_roles=sup_data.get("core_roles", _sup_defaults.core_roles),
        timezone=str(sup_data.get("timezone", _sup_defaults.timezone)),
        transcripts_enabled=bool(
            sup_data.get("transcripts_enabled", _sup_defaults.transcripts_enabled)
        ),
        archive_channel=sup_data.get("archive_channel", _sup_defaults.archive_channel),
        private_archive_channel=sup_data.get(
            "private_archive_channel", _sup_defaults.private_archive_channel
        ),
        transcript_max_messages=int(
            sup_data.get(
                "transcript_max_messages", _sup_defaults.transcript_max_messages
            )
        ),
        transcript_retention_days=int(
            sup_data.get(
                "transcript_retention_days", _sup_defaults.transcript_retention_days
            )
        ),
        satisfaction_enabled=bool(
            sup_data.get("satisfaction_enabled", _sup_defaults.satisfaction_enabled)
        ),
        satisfaction_window_days=int(
            sup_data.get(
                "satisfaction_window_days", _sup_defaults.satisfaction_window_days
            )
        ),
        escalation_enabled=bool(
            sup_data.get("escalation_enabled", _sup_defaults.escalation_enabled)
        ),
        escalation_threshold_hours=float(
            sup_data.get(
                "escalation_threshold_hours", _sup_defaults.escalation_threshold_hours
            )
        ),
        escalation_repeat_hours=float(
            sup_data.get(
                "escalation_repeat_hours", _sup_defaults.escalation_repeat_hours
            )
        ),
        escalation_check_minutes=int(
            sup_data.get(
                "escalation_check_minutes", _sup_defaults.escalation_check_minutes
            )
        ),
        escalation_ping_role=bool(
            sup_data.get("escalation_ping_role", _sup_defaults.escalation_ping_role)
        ),
        dashboard_enabled=bool(
            sup_data.get("dashboard_enabled", _sup_defaults.dashboard_enabled)
        ),
        dashboard_inactive_days=int(
            sup_data.get(
                "dashboard_inactive_days", _sup_defaults.dashboard_inactive_days
            )
        ),
        dashboard_inactive_limit=int(
            sup_data.get(
                "dashboard_inactive_limit", _sup_defaults.dashboard_inactive_limit
            )
        ),
    )

    # Intents
    intents_data = raw_cfg.get("intents", {})
    intents = IntentsConfig(
        members=bool(intents_data.get("members", True)),
        message_content=bool(intents_data.get("message_content", True)),
    )

    app_config = AppConfig(
        discord_token=discord_token,
        database_path=database_path,
        log_level=log_level,
        intents=intents,
        community=community,
        roles=roles,
        channels=channels,
        tickets=tickets,
        sheets_reporting=sheets,
        welcome=welcome,
        events=events,
        anti_spam=anti_spam,
        onboarding=onboarding,
        operations=operations,
        support=support,
    )

    return app_config
