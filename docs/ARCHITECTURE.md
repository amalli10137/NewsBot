# NewsBot — System Architecture Blueprint

NewsBot is an always-on personal intelligence and messaging daemon running on a **Mac mini**, designed to replace passive scrolling across X, Instagram, and Reddit with high-signal **iMessage** briefs, breaking-news alerts, Instagram DM relays, and curated educational discovery.

---

## 1. High-Level Architecture

```mermaid
flowchart LR
    subgraph Sources["External Sources"]
        X["X / Twitter (Dedicated Read-Only Account)"]
        IG["Instagram Direct Inbox (Phase 2)"]
        RD["Reddit (Curated Subreddits)"]
        RSS["Local News, Science & RSS"]
        YT["YouTube RSS (Phase 3)"]
    end

    subgraph Collectors["Ingestion Layer (Serialized & Low-RAM)"]
        PWX["Ephemeral Playwright Browser (X GraphQL Intercept)"]
        PWIG["Ephemeral Playwright Browser (IG Inbox Read-Only)"]
        HTTP["Async HTTP / RSS Collectors"]
    end

    subgraph Core["NewsBot Daemon (Python asyncio + launchd)"]
        DB[("SQLite WAL + FTS5 + Pure-Python Vectors")]
        TRIAGE["Fast Triage & Clustering (Gemini Flash)"]
        BREAK["Breaking-News Gate (Corroboration + Quiet Hours)"]
        SYNTH["Brief Synthesizer & Chat Agent (Gemini Pro)"]
        SCHED["Scheduler (Morning / Evening / Polling)"]
    end

    subgraph Comms["Native macOS iMessage Harness"]
        CHATDB["Messages chat.db Listener (Read-Only)"]
        OSASCRIPT["Messages.app Sender (AppleScript)"]
    end

    USER(("You on iPhone / Mac"))

    X --> PWX
    IG --> PWIG
    RD --> HTTP
    RSS --> HTTP
    YT --> HTTP

    PWX --> DB
    PWIG --> DB
    HTTP --> DB

    SCHED --> PWX
    SCHED --> PWIG
    SCHED --> HTTP
    SCHED --> SYNTH

    DB --> TRIAGE
    TRIAGE --> DB
    TRIAGE --> BREAK
    BREAK --> OSASCRIPT
    DB --> SYNTH
    SYNTH --> OSASCRIPT

    OSASCRIPT --> USER
    USER --> CHATDB
    CHATDB --> SYNTH
```

### Key Architectural Choices

| Area | Decision | Why |
| :--- | :--- | :--- |
| **Stack** | **Python 3.12+ (`uv`)**, `asyncio`, Pydantic, `google-genai`, Playwright, `sqlite3` | Best ecosystem for fast iteration, clean structured LLM outputs, zero build step, and drop-in modular collectors. |
| **Target Hardware** | **Develop on modern Mac → Deploy to older Intel Mac mini (macOS 12+)** | Influences memory footprint, binary wheel compatibility, `chat.db` schema support, and browser engine selection (detailed in §6). |
| **Storage** | **SQLite (WAL mode)** + built-in `FTS5` + pure-Python float-array cosine similarity | Zero external DB services, ~10 lines of pure Python for semantic clustering (no heavy C++/Rust native wheel issues on older Intel macOS). |
| **iMessage Identity** | **Dedicated Apple ID** signed into `Messages.app` on the Mac mini | NewsBot appears as its own contact with a clean, reliable two-way chat thread. |
| **X Ingestion** | **Dedicated read-only X account** via persistent Playwright profile + GraphQL interception | Zero API cost, zero risk to your personal X account, structured JSON payloads instead of fragile CSS scraping. |
| **LLM Backend** | **Cloud Gemini API** (Flash for triage/clustering, Pro for briefs/chat) | Offloads all heavy AI compute off the Mac mini; ~\$2–\$8/month with high synthesis quality. |
| **Configuration** | **Interactive `newsbot setup` wizard** writing gitignored `.env` + `config/local.yaml` | All personal details (phone/Apple ID, schedule, quiet hours, local city/feeds, lists) are configured per machine at setup time — never hardcoded. |

---

## 2. Ingestion Layer (Modular Collectors)

Every source implements a single base interface (`Collector.collect() -> list[RawItem]`), making it trivial to add new sources later without touching the core pipeline.

### 2.1 X / Twitter Collector (Primary Breaking & Insider Source)
- **Dedicated Read-Only Account**: Uses a separate X account following your target researchers, journalists, and curated Lists (e.g., `AI-Insiders`, `Global-Politics`, `Local-Politics`, `Science-Math`).
  - *Warm-up tip*: After creating the new X account, follow your core accounts / set up Lists manually in a normal session for a day before turning on automated polling so X's anti-bot heuristics see a normal account profile.
- **Network Interception**: Playwright launches a persistent browser profile (`data/browser_profile/x`) logged in once via `newsbot auth x`, navigates to your Lists / chronological `Following` tab (`HomeLatestTimeline`, `ListLatestTweetsTimeline`), and captures X's GraphQL JSON responses directly.
- **Ephemeral, Low-RAM Execution**: On each polling cycle (randomized 12–18 min waking, 30–45 min overnight), Playwright **opens the browser, scrolls 2–4 pages, stores new tweets, and closes the browser cleanly**. This keeps idle RAM under ~100 MB on an older Mac mini.
- **Session Expiry Self-Healing**: If X redirects to login or throws a challenge, the collector pauses X polling cleanly (no retry storms) and sends a single iMessage alert: *"X session expired — run `newsbot auth x` on the Mac mini."*

### 2.2 Reddit & Local / Science RSS Collectors (Phase 1)
- **Reddit**: Free read-only JSON/RSS polling across user-selected subreddits (e.g., `r/MachineLearning`, `r/LocalLLaMA`, `r/science`, `r/geopolitics`, local city/state subreddit).
- **RSS / Atom (`feedparser`)**: Local news outlets (vital for local politics), arXiv feeds (`cs.AI`, `cs.LG`), science/math publications (`Quanta`, `Nature`), and Substacks.

### 2.3 Instagram DM Collector (Phase 2 — Read-Only Relay)
- **Mechanism**: Separate persistent Playwright profile (`data/browser_profile/instagram`), **serialized** with the X collector via an `asyncio.Lock` so two browsers never run simultaneously on the Mac mini.
- **No "Seen" Receipt Leak**: Reads the inbox metadata payload (`direct_v2/inbox`) on `instagram.com/direct/inbox/` *without* clicking into conversations — giving sender, snippet/media type, and timestamp without marking messages Seen.
- **Noise Controls**: Deduplicates by `thread_id` + `item_id` in SQLite, ignores your own messages, supports per-thread mute rules via iMessage.
- **Future Phase 2b (Optional)**: Opt-in two-way reply command, disabled by default to avoid Meta automation risk.

### 2.4 Discovery & YouTube Collector (Phase 3)
- **YouTube**: Zero-auth official RSS feeds (`youtube.com/feeds/videos.xml?channel_id=...`) for channels like 3Blue1Brown, paired with optional transcript fetching so NewsBot summarizes *why* a release is worth watching.
- **Curiosity / Learning Feeds**: Philosophy, biohacking, math, and deep-essay sources (Hacker News, LessWrong, Substacks, high-novelty X/Reddit threads) ranked into a separate "You May Find This Interesting" daily brief.

---

## 3. Intelligence & Curation Pipeline

```mermaid
sequenceDiagram
    participant C as Collectors
    participant D as SQLite Store
    participant F as Gemini Flash (Triage)
    participant G as Breaking Gate
    participant P as Gemini Pro (Synthesis)
    participant I as iMessage

    C->>D: Store normalized RawItems (URL & ID dedup)
    F->>D: Batch-triage untriaged items (every ~15 min)
    F->>D: Write topic, scores, summary & Story Cluster link
    F->>G: Evaluate high-urgency Story Clusters
    alt Passes breaking + corroboration + quiet-hours rules
        G->>I: Send immediate Breaking Alert
    end
    Note over P,I: At configured Morning & Evening times
    P->>D: Load top ranked Story Clusters since last brief
    P->>I: Deliver numbered, scannable brief with insider quotes
```

### 3.1 Story Clustering & Insider Weighting
- Posts about the same developing story are merged into a single **Story Cluster** using Gemini embeddings (pure-Python cosine similarity against recent active clusters) + Flash confirmation.
- Accounts in `vip_sources` (e.g., frontier lab researchers, key journalists, local reporters) receive a score boost and their commentary is preserved inside the brief (*"What insiders are saying: ..."*).

### 3.2 Breaking-News Interrupt Gate
An immediate iMessage alert triggers **only** when all four checks pass:
1. **Urgency**: `breaking_score >= 8.5` (or `>= 8.0` from a Tier-1 VIP primary source).
2. **Corroboration**: ≥2 independent sources/authors in the same Story Cluster within 30 minutes, **or** 1 Tier-1 primary/official source.
3. **Cooldown**: The Story Cluster has not already triggered an alert (unless a material escalation happens later).
4. **Quiet Hours**: Configured at setup time (e.g., 11:00 PM – 7:00 AM); normal breaking alerts queue for the morning brief and only `emergency >= 9.5` breaks through.

### 3.3 Numbered Briefs & Natural-Language Tuning
Every brief item is numbered (`[1]`, `[2]`, `[3]`, ...) so interacting over iMessage is effortless:
- `"more on 2"` → pulls full source tweets, insider replies, and links for item `[2]`
- `"links 1 4"` → sends clean URLs
- `"less like 3"` / `"mute @handle"` / `"add 3Blue1Brown"` → updates your preference profile in SQLite so future triage & briefs adapt automatically

---

## 4. Two-Way Native iMessage Harness

With a **dedicated Apple ID** signed into `Messages.app` on the Mac mini:

- **Inbound (`chat.db` Listener)**:
  - Polls `~/Library/Messages/chat.db` (read-only SQLite) every 1–2 seconds for `ROWID > last_seen_rowid`.
  - **Cross-macOS Decoding**: Reads `message.text` first (standard on macOS 12 Monterey) and falls back to decoding binary `message.attributedBody` (`NSAttributedString` streamtyped format used on macOS 13+) — ensuring identical behavior across modern dev Macs and older Intel Mac minis.
  - **Strict Sender Allowlist**: Only processes messages where `is_from_me = 0` and `handle.id` matches your configured phone number / Apple ID.
- **Outbound (`Messages.app` AppleScript)**:
  - Sends via `osascript` targeting `Messages.app`, chunking long briefs at section boundaries (~1,500 chars per bubble) so they arrive cleanly ordered.
- **Interactive Agent (`Gemini Pro` + Tool Calling)**:
  - Tools: `get_story_details(index)`, `search_archive(query)`, `update_preferences(...)`, `run_brief_now()`, `check_status()`, and optional `web_grounding(query)` for deep follow-ups.

---

## 5. Core Data Model (`data/newsbot.db`)

| Table | Purpose |
| :--- | :--- |
| `raw_items` | Deduplicated ingested posts/articles/videos (`source`, `external_id`, author, URL, text, metadata) |
| `item_analysis` | Gemini Flash outputs: topic, `importance_score`, `breaking_score`, `novelty_score`, 1-line summary, embedding BLOB |
| `story_clusters` | Grouped multi-source events with headline, aggregate score, `alerted_at`, `brief_id` |
| `briefs` & `brief_items` | Sent morning/evening/discovery briefs + numbered `[1]..[N]` item lookup for follow-up texts |
| `ig_messages` | Tracked Instagram DM `thread_id`, `last_item_id`, sender, snippet, `relayed_at`, mute state |
| `imessage_history` | Two-way conversation log + `last_processed_rowid` checkpoint |
| `preferences` & `feedback` | Topic weights, VIP handles, muted accounts/keywords, YouTube channels, feedback events |
| `collector_health` | Last run status, consecutive error count, session validity per collector |

---

## 6. Intel Mac Mini Compatibility & Deployment Design

Because NewsBot is developed on a modern Mac and deployed to an older **Intel (`x86_64`) Mac mini** (e.g., 2014/2015 running macOS 12 Monterey+), the architecture builds in four safeguards from day one:

1. **Browser Engine Portability (macOS 12 Support)**:
   - Newer Playwright Chromium builds drop macOS 12 support. NewsBot's browser config supports `engine: chromium | firefox | webkit` AND an optional `executable_path` (e.g., Firefox ESR or a Monterey-compatible Chrome/Chromium binary) so switching engines on the Mac mini is a 1-line config change.
2. **Low-RAM Discipline**:
   - Ephemeral browser sessions (launch → scrape → close) + global browser `asyncio.Lock` (never run X and IG browsers concurrently) keep idle RAM under ~100 MB and peak RAM safe even on 4–8 GB RAM.
   - Zero heavy local ML packages (`torch`, `numpy`, `sqlite-vec` not required); vector similarity uses Python stdlib `array('f')` + `math`.
3. **Portable Setup & Diagnostics CLI**:
   - `newsbot setup`: Interactive wizard prompting for API key, iMessage handle, brief times, quiet hours, timezone, local city/feeds, subreddits, and X Lists — generating `.env`, `config/local.yaml`, and a machine-specific `launchd` plist.
   - `newsbot doctor`: Preflight diagnostic checking macOS version, CPU arch, `chat.db` Full Disk Access, Messages.app AppleScript permission, Gemini API connectivity, and browser launchability.
   - `newsbot auth x` / `newsbot auth ig`: Opens the persistent browser window once so you can sign in interactively (locally or via Tailscale + macOS Screen Sharing).
4. **Public Repo Hygiene**:
   - All secrets, cookies, phone numbers, Apple IDs, local feeds, and SQLite databases live strictly in gitignored paths (`.env`, `config/local.yaml`, `data/`).

---

## 7. Proposed Repository Structure

```text
NewsBot/
├── pyproject.toml              # uv-managed dependencies & `newsbot` CLI entrypoint
├── .env.example                # GEMINI_API_KEY template
├── config/
│   ├── example.yaml            # Committed template for topics, schedules, collectors
│   └── local.yaml              # Gitignored personal config (generated by `newsbot setup`)
├── docs/
│   └── ARCHITECTURE.md         # This architecture blueprint
├── src/newsbot/
│   ├── main.py                 # Async daemon, scheduler & health watchdog
│   ├── cli.py                  # setup, doctor, auth, run, brief-now, chat-test
│   ├── config.py               # Pydantic settings + YAML loader
│   ├── db/                     # SQLite WAL store, migrations, FTS5 & vector search
│   ├── collectors/             # base.py, x_playwright.py, reddit.py, rss.py, ig_dm.py, youtube.py
│   ├── pipeline/               # triage.py (Flash), cluster.py, breaking.py, synthesizer.py (Pro)
│   ├── imessage/               # reader.py (chat.db), sender.py (osascript), agent.py
│   └── utils/                  # browser.py (serialized lock + engine config), logging, chunking
├── scripts/
│   └── com.newsbot.agent.plist.tmpl
└── tests/
```

---

## 8. Phased Implementation Plan

1. **Phase 1 — Core MVP (News + Two-Way iMessage + Setup CLI)**
   - Project scaffolding (`uv`, SQLite WAL + FTS5 + pure-Python embeddings, Pydantic config).
   - `newsbot setup` interactive wizard, `newsbot doctor` diagnostic CLI, and a terminal `newsbot chat` dry-run mode for testing on a dev Mac before switching to Messages.app.
   - Native iMessage harness (`chat.db` dual `text`/`attributedBody` reader + AppleScript sender + allowlist).
   - X Playwright collector (ephemeral persistent profile + GraphQL interception) + Reddit & RSS collectors.
   - Gemini Flash triage/clustering + Breaking-News Gate + Gemini Pro morning/evening brief & interactive Q&A.
   - Mac mini `launchd` deployment template + watchdog health alerts.
2. **Phase 2 — Instagram DM Relay**
   - Separate persistent Playwright profile reading Instagram inbox metadata without marking messages Seen.
   - Deduped iMessage relay + mute/filter controls over iMessage.
3. **Phase 3 — "You May Find This Interesting" Discovery Brief**
   - YouTube channel RSS + transcript summaries (3Blue1Brown, etc.) and curiosity feeds (philosophy, biohacking, science, math).
   - Daily discovery brief + natural-language recommendation tuning over iMessage.
