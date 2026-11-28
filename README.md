# NewsBot

An always-on personal news & discovery agent designed to run on a Mac mini and communicate via **iMessage** — eliminating mindless social media scrolling while keeping high-signal access to breaking news, insider commentary, direct messages, and curated educational content.

## Core Goals

- **Replace social media feeds (X, Instagram, Reddit)** without losing high-signal, real-time updates from researchers, lab insiders, journalists, and domain experts.
- **Topic focus**:
  - Artificial Intelligence (high priority)
  - Global & local politics
  - Science & mathematics
  - Expanding discovery topics (philosophy, biohacking, deep-dive educational content, etc.)
- **Zero-scroll delivery via iMessage**:
  - **Morning & Evening Briefs**: Curated, deduplicated summaries of the most important and interesting developments.
  - **Immediate Breaking Alerts**: Real-time iMessage notifications when major breaking news drops.
  - **Two-way iMessage harness**: Ask follow-up questions, tune preferences, or request deeper dives directly over iMessage.

## Planned Capabilities & Roadmap

### Phase 1 — Core Ingestion, Curation & iMessage Briefs
- Continuous background collection from X and other social/news feeds.
- Filtering, deduplication, ranking, and summarization tuned to personal interests.
- Scheduled morning & evening digests + breaking-news interrupt alerts via iMessage on macOS.

### Phase 2 — Instagram DM Relay
- Monitor Instagram Direct Messages and relay incoming messages through iMessage (so there is no need to open the Instagram app).

### Phase 3 — "You May Find This Interesting" Discovery Brief
- Daily curiosity & learning brief covering politics, philosophy, science, biohacking, and more.
- Release alerts for favorite educational creators (e.g., YouTube channels like 3Blue1Brown).
- Feedback loop over iMessage to continuously tune recommendations.

## Runtime Environment

- Target host: Always-on **Mac mini** (macOS, Intel or Apple Silicon) for native iMessage integration and background scheduling.

## Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full system blueprint, data model, Intel Mac mini compatibility notes, and phased implementation plan.

## Quickstart (Phase 1)

```bash
# 1. Install dependencies with uv
uv sync

# 2. Interactive setup (writes gitignored .env and config/local.yaml)
uv run newsbot setup

# 3. Install Playwright browser (use firefox if deploying to an older macOS 12 Mac mini)
uv run playwright install chromium

# 4. Run preflight checks
uv run newsbot doctor

# 5. Sign into your dedicated read-only X account once
uv run newsbot auth x

# 6. Test a live collection + dry-run brief + local terminal chat
uv run newsbot collect
uv run newsbot brief --dry-run
uv run newsbot chat

# 7. Run continuously (or install as a macOS launchd background daemon)
uv run newsbot run
uv run newsbot install-launchd
```
