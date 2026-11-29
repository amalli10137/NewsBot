# NewsBot

An always-on personal news, Instagram DM relay, and curiosity discovery agent built for a **Mac mini** and delivered via **iMessage** — eliminating mindless social media scrolling while preserving high-signal access to breaking news, insider commentary, DMs, and educational content.

## Features (All 3 Phases Implemented)

- **Core News & Breaking Alerts (Phase 1)**:
  - **X / Twitter** (ephemeral Playwright persistent profile with GraphQL timeline interception for chronological Following & curated Lists, VIP insider quotes, and session-expiry alerts).
  - **Reddit & RSS/Atom** (curated subreddits + local politics, arXiv, science & math feeds).
  - **Gemini 4 Hydrogen** (`low` thinking) batch triage & pure-Python embedding StoryCluster deduplication + **Breaking-News Gate** (VIP overrides, corroboration checks, quiet-hours protection).
  - **Gemini 4 Hydrogen** (`medium` thinking, easily swappable to `gemini-4-neon`) numbered Morning & Evening iMessage briefs + natural two-way native macOS iMessage chat (ask follow-ups, request links, search the archive, tweak schedules, or tune sources in plain English).
- **Read-Only Instagram DM Relay (Phase 2)**:
  - Serialized ephemeral Playwright inbox polling (`direct_v2/inbox`) **without clicking into threads** (zero "Seen" receipts).
  - Deduplicated iMessage relay bubbles with group-chat filtering and one-text muting (`"mute IG @handle"`).
- **"You May Find This Interesting" Discovery Brief (Phase 3)**:
  - Daily midday curiosity brief combining zero-auth **YouTube channel RSS** releases (e.g., 3Blue1Brown, Veritasium), **Hacker News** deep dives, and high-novelty essays/threads across philosophy, science, math, politics, and biohacking.
  - Tune anytime over iMessage (`"add YouTube @veritasium"`, `"add subreddit biohackers"`, `"more philosophy"`).

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — System blueprint, data model, Intel Mac mini compatibility notes, and security hygiene.
- [docs/MAC_MINI_DEPLOY.md](docs/MAC_MINI_DEPLOY.md) — Complete deployment checklist for an always-on Mac mini (including 2014/2015 Intel macOS 12 Monterey setup, dedicated Apple ID, Full Disk Access, `pmset`, Tailscale, and `launchd`).

## Quickstart

```bash
# 1. Install dependencies with uv
uv sync

# 2. Interactive setup (writes gitignored .env and config/local.yaml)
uv run newsbot setup

# 3. Install Playwright browser (use firefox if deploying to macOS 12 Intel Mac mini)
uv run playwright install chromium

# 4. Run preflight diagnostics
uv run newsbot doctor

# 5. Sign into your dedicated read-only X account (and optionally Instagram for DM relay)
uv run newsbot auth x
uv run newsbot auth ig

# 6. Test a live cycle, briefs, IG check, and interactive terminal chat
uv run newsbot collect
uv run newsbot brief --dry-run
uv run newsbot discovery --dry-run
uv run newsbot check-ig --dry-run
uv run newsbot chat

# 7. Run continuously or install as a macOS launchd background daemon
uv run newsbot run
uv run newsbot install-launchd --load-now
```
