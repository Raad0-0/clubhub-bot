# ClubHub 🏛️
### Discord Club Server & Management Bot

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-brightgreen.svg)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.3+-blue.svg)](https://github.com/Rapptz/discord.py)
[![Code Style: Black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)

**ClubHub** is an open-source, production-ready Discord bot and server management blueprint tailored for student clubs, societies, volunteer organizations, technical interest groups, and role-based communities.

It provides a unified foundation for **triage-first ticket handling**, **private & sensitive concern routing**, **automated voice & text ticket cleanup**, **event coordination with interactive RSVP & Q&A moderation**, and **personal/community reminders**—without hardcoding a single channel, role name, or community identity.

---

## 🌟 Key Features

* **Configurable Triage-First Support**:
  * Persistent entry panel with interactive Modals.
  * Requests are held in a restricted review queue (`#support-review`) for staff acceptance before any channels are created.
* **Segregated Sensitive Concerns**:
  * Separate routing for confidential welfare/HR complaints directly to designated officers (`#private-review`).
  * Automatic neutral category/channel identifiers (e.g. `TICKET-0042`) protect member confidentiality.
* **Strict One-Request-Per-Member Policy**:
  * Prevents duplicate requests across all categories; survives bot restarts via persistent SQLite state.
* **Atomic Staff Acceptance**:
  * Prevents concurrent race conditions when multiple staff members review incoming tickets.
  * Automatically provisions a private category, text discussion channel, and temporary voice channel for the requester and handling team.
* **Intelligent Auto-Cleanup (OR-Based Policy)**:
  * Keeps ticket spaces open as long as a human has sent a text message within the inactivity window **OR** at least one person remains in the ticket voice channel.
  * 15-minute advance warning broadcast with interactive `[Keep Open]` extension button.
  * Clean, automated teardown of text, voice, and category resources upon closure.
* **Resilient Across Downtime & Restarts**:
  * Recovers active ticket controls upon restart.
  * Overdue tickets receive a gentle grace period rather than sudden deletion.
* **Meetings, Events, RSVP & Moderated Q&A**:
  * Committee drafts, schedules, and broadcasts events.
  * Members respond with `[Going]`, `[Maybe]`, `[Can't Attend]` and submit questions through an organizer moderation queue.
  * Publishing also mirrors the event to Discord's native Scheduled Events tab (bot needs **Manage Events**; failure never blocks publishing) and members get pre-event DM reminders (24h + 1h by default, restart-safe).
  * Attendance check-in by tap-button on the event card and/or organizer code word (`!event open_checkin <id>`); summaries show checked-in vs no-shows.
  * Concluding an event DMs attendees a 1–5 star feedback prompt with optional comment (anonymous to organizers by default); `!event summary <id>` shows average, response rate, and comments.
  * Calendar export: **Add to Calendar** button or `!event calendar <id>` gives an `.ics` file plus a Google Calendar link. Configured under `events:` in YAML.
* **Personal & Activity Reminders**:
  * Custom time-based reminders delivered to members or designated channels.
* **Anti-Spam & Raid Protection**:
  * Scam filter (free-Nitro/MrBeast/crypto patterns + lookalike domains) with allowlisted club links, mass-mention limits (stricter for new accounts), and join-flood raid mode that temporarily slowmodes public channels.
  * Repeat offenders escalate delete → timeout → ban-button alert in `#bot-log` (Admin/Core only); `!antispam` / `/antispam_status` admin tools. Configured under `anti_spam:` in YAML.
* **Welcome & Interests (Onboarding)**:
  * Joining = general member: auto-role on join, no application/approval. Friendly welcome with an interest picker (`!interests` / `/interests`); interests stored in SQLite and mirrored to same-named roles if they exist.
  * Committee interest analytics (`!interest_stats`) for planning events toward what members pick; `/whois` single-member profile; compact `!members [filter] [page]` table + `!members_csv` export (Committee/Core/Admin); opt-in birthday + join-anniversary announcements.
  * Committee-only team-role self-assign (`!team_roles` / `/team_roles`) — Admin/HR/Core Committee can never be self-assigned. Panels are split because Discord can't hide a public message's components per-user: Admin posts the public interests+birthday panel with `!onboarding_panel` (everyone-safe), and Committee/Core/Admin post the team-role panel with `!team_panel` in a Committee-only channel. Configured under `onboarding:` in YAML.
* **Club Operations**:
  * Meeting mode (`!meeting_start`): agenda, attendance check-in button, end-of-meeting minutes modal (decisions/notes/action items) posted to `#meeting-notes`; action items become tasks. `!meetings` lists past meetings.
  * Task board (`!task_create @member Title ; YYYY-MM-DD`): Committee assignees only, todo/doing/done, `!tasks mine|team|overdue`, daily overdue DM nudge (once per task per day).
  * Polls & elections (`!poll_create Question? ; A | B` or `!poll Question? | A | B`, `!election_create`): anonymous voting, results hidden until close (elections: hidden from everyone, creator included; Committee-only voting by default), turnout shown, auto-close at deadline. Ballots store no user ID (HMAC-keyed; see `operations_cog.py` docstring for the honest anonymity limit).
  * Announcement approval (`/announce`, **optional, off by default** — `operations.announcement_approval_enabled`): Core/HR/Event Management normally post directly and `@everyone` is controlled by Discord role permissions. If enabled: Committee drafts → private `#announcement-approval` → any Core Committee member approves/rejects; an `@everyone` ping needs a second explicit approver confirmation.
  * Budget log in BDT (`!budget_add expense 1250 Food lunch`, `!budget_expense 1250 Food lunch`, `!budget_income 5000 Sponsorship name`, `!budget`, `!budget_csv`): integer-paisa math, Committee adds, Core/Admin view and void (never hard-deleted).
  * Equipment/room booking (`!items`, `!book Camera ; 2026-12-20 10:00 ; 2026-12-20 12:00`): overlap conflicts rejected with who/when, reminder DM before start. Inventory starts empty; Core/Admin add items.
  * Resource library (`!resource_add`, `!resources keyword`, `/resources`): Committee adds http/https links, everyone searches. Configured under `operations:` in YAML.
* **Support Upgrades & Dashboard (Phase 5)**:
  * Ticket transcripts: on closure a plain-text `.txt` transcript (metadata + full message history, Asia/Dhaka times) is posted to private `#ticket-archive`; sensitive tickets go only to HR-only `#private-ticket-archive`. Declined requests get a short archive record. Transcript text is also kept in SQLite — if an archive channel is missing, closure still succeeds and staff can re-export with `!transcript ticket-0001` (Support/Core; sensitive HR/Core). Optional retention purge (`support.transcript_retention_days`, default keep forever).
  * Satisfaction rating: requester is DMed 1–5 star buttons + optional comment on close (changeable for 7 days); `!satisfaction` summary for Support/HR/Core, with sensitive-ticket comments visible only to HR/Core.
  * Escalation: tickets unanswered for 12h (pending review, or open with no staff reply / requester follow-up unanswered) ping Support — HR for sensitive — in the review channel, re-pinging every 24h until answered; DB-claimed so restarts never double-ping.
  * Committee dashboard (`!dashboard` / `/dashboard`, Committee/Core): members + joins, top interests, event attendance trend, ticket stats + satisfaction, tasks, possibly-inactive members; budget balance section shown only to Core/Admin. Configured under `support:` in YAML.
* **Optional Google Sheets Audit Register**:
  * Seamless reporting to Google Sheets with an offline local SQLite retry queue so API interruptions never affect ticket support.

---

## 🏗️ Suggested Server Blueprint

ClubHub includes a battle-tested server structure that communities can adopt or map into existing channels:

```text
START HERE
├── #welcome             (Member greeting & resource index)
├── #rules               (Community guidelines & conduct)
└── #server-guide        (Server orientation)

COMMUNITY INFORMATION
├── #announcements       (Official broadcasts)
├── #events              (Upcoming meetings & events with RSVP)
└── #event-questions     (Approved Q&A discussion)

COMMUNITY
├── #general, #introductions, #resources, #showcase, #collaboration
└── Community Lounge (Voice)

SUPPORT
└── #open-a-ticket       (Persistent interactive support panel)

TICKET-XXXX (Temporary Private Spaces generated on acceptance)
├── #discussion          (Text channel for requester & handlers)
└── Support Voice        (Dedicated voice channel)

OPERATIONS & RESTRICTED
├── #organizer-discussion, #meeting-planning, Organizer Meeting (VC)
├── #support-review      (Restricted to Support Team)
├── #private-review      (Restricted to Welfare/HR)
└── #bot-log             (Restricted to Administrators)
```

See [docs/server_blueprint.md](docs/server_blueprint.md) for detailed role permissions.

---

## 🚀 Quick Start

### 1. Requirements
* Python 3.10+
* Discord Bot Token (with `Server Members` and `Message Content` intents enabled)

### 2. Installation
```bash
# Clone the repository
git clone https://github.com/Raad0-0/clubhub-bot.git
cd clubhub-bot

# Create virtual environment
python -m venv venv
# Linux/macOS:
source venv/bin/activate
# Windows:
venv\Scripts\activate

# Install dependencies and the clubhub package itself
# (the editable install is what makes `python -m clubhub.main` work)
pip install -r requirements.txt
pip install -e .
```

### 3. Configuration
```bash
cp .env.example .env
cp config.example.yaml config.yaml
```
1. Add your `DISCORD_TOKEN` in `.env`.
2. Configure roles, channels, and categories in `config.yaml`.

### 4. Running the Bot
```bash
python -m clubhub.main
```
First, sync the slash commands once (admin only) — they will not appear
in Discord until this is run:
```text
!clubhub sync
```
Then, in your server's support channel (e.g., `#open-a-ticket`), deploy the interactive entry panel:
```text
!post_panel
```
> Note: `config.yaml` is intentionally not tracked in git (it holds your
> server's real roles/channels). On a fresh clone, create it from
> `config.example.yaml` as above, or point `CONFIG_PATH` at your config.
> Hosts that deploy straight from git (Render/Discloud) therefore need the
> config supplied there — see "Deploying on Render" below. Without it the
> bot starts from `config.example.yaml` defaults (wrong role/channel names
> for your server).

---

## ☁️ Deploying on Render (free tier)

`render.yaml` in the repo root is a ready blueprint (free plan, `/health`
health check, `python main.py` start). Create the service from this repo,
then set these environment variables in the Render dashboard:

| Env var | Value |
|---|---|
| `DISCORD_TOKEN` | Your bot token (required) |
| `CLUBHUB_CONFIG_YAML` | The **full contents of your real `config.yaml`**, pasted as one value. Takes precedence over any config file; invalid YAML fails startup loudly instead of silently using example defaults. Never commit it. |
| `KEEPALIVE_URL` | Optional: this service's public URL + `/health`, set after first deploy |

**Keep-alive:** Render free services spin down after ~15 minutes without
inbound traffic, which takes the bot offline. Either set `KEEPALIVE_URL`
(the bot pings itself every 10 minutes by default;
`KEEPALIVE_INTERVAL_SECONDS` to change) or point an external pinger
(e.g. UptimeRobot) at `/health` — the external pinger is more reliable.

**⚠️ Ephemeral database:** Render free has no persistent disk, so
`clubhub.db` (tickets, interests, transcripts, ratings, budget, …) is
wiped on every redeploy/restart/spin-down. Backups/restore are planned;
until then, treat free-tier data as temporary, or move to a host with
persistent storage.

After the first deploy, run `!clubhub sync` once in Discord so slash
commands appear, then post the panels (`!post_panel`, `!onboarding_panel` in a public
channel, `!team_panel` in a Committee-only channel).

---

## 🧪 Testing

ClubHub comes with an automated unit and integration test suite:
```bash
pytest
```

---

## 📚 Documentation

* [Complete In-Discord Setup & User Guide](docs/discord_user_guide.md)
* [Setup & Discord Developer Guide](docs/setup.md)
* [Server Structure & Permissions Blueprint](docs/server_blueprint.md)
* [Production Deployment (systemd & Docker)](docs/deployment.md)
* [Google Sheets Integration Guide](docs/sheets_integration.md)
* [Full Public Project Proposal (PROPOSAL.md)](PROPOSAL.md)

---

## 📄 License
This project is licensed under the [MIT License](LICENSE).
