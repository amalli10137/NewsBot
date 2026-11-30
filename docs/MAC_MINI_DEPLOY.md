# Mac Mini Deployment Guide

Step-by-step guide to deploy **NewsBot** onto an always-on **Mac mini** (including older **2014/2015 Intel `x86_64`** models running macOS 12 Monterey or newer).

---

## 1. One-Time Mac Mini OS & Power Setup

1. **Prevent sleep & auto-restart on power loss** (run in Terminal on the Mac mini):
   ```bash
   sudo pmset -a sleep 0 disksleep 0 displaysleep 10 autorestart 1 womp 1
   ```
2. **Remote access (recommended)**:
   - Install **Tailscale** and enable **System Settings → Sharing → Screen Sharing** (VNC) and **Remote Login** (SSH).
   - That lets you refresh an X or Instagram browser session from anywhere in 30 seconds if a platform ever asks for 2FA.
3. **Dedicated Apple ID for NewsBot**:
   - Create a free secondary Apple ID (e.g., `yourname.newsbot@icloud.com`).
   - Sign into **Messages.app** on the Mac mini using that Apple ID.
   - Send one test iMessage from the Mac mini to your personal iPhone and reply from your iPhone so the thread is initialized.
   - Save NewsBot's Apple ID as a contact ("NewsBot") on your iPhone!

---

## 2. Clone & Install NewsBot

```bash
# Install uv (fast Python + virtualenv manager)
curl -LsSf https://astral.sh/uv/install.sh | sh

git clone https://github.com/amalli10137/NewsBot.git
cd NewsBot
uv sync
```

### Browser Engine & Node 20 Note for 2014/2015 Intel Mac Minis (macOS 12 Monterey)
Recent Playwright builds bundle Node 22/24 compiled against macOS 13.5+ (`__libcpp_verbose_abort`), and recent Chromium builds dropped macOS 12 support. If you are on **macOS 12 Monterey**:
1. Download an official macOS-12-compatible **Node 20** runtime into `data/node` (NewsBot detects it automatically, including under `launchd`):
   ```bash
   mkdir -p data/node && curl -fsSL https://nodejs.org/dist/v20.19.6/node-v20.19.6-darwin-x64.tar.gz | tar -xz --strip-components=1 -C data/node
   ```
2. Choose **`firefox`** during `newsbot setup`, then install Firefox using that Node 20 runtime:
   ```bash
   PLAYWRIGHT_NODEJS_PATH="$PWD/data/node/bin/node" uv run playwright install firefox
   ```
On **macOS 13+ Ventura / Sonoma / Sequoia / Tahoe**, `chromium` works out of the box:
```bash
uv run playwright install chromium
```

---

## 3. Interactive Setup & Permissions

1. Run the setup wizard:
   ```bash
   uv run newsbot setup
   ```
   *(When ready for live iMessage delivery, choose `n` for dry-run mode or set `imessage.dry_run: false` in `config/local.yaml`.)*

2. **Grant macOS Full Disk Access** (required to read `~/Library/Messages/chat.db` read-only):
   - Open **System Settings → Privacy & Security → Full Disk Access**.
   - Click `+` and add:
     - **Terminal.app** (for testing via Terminal)
     - Your Python binary inside `.venv/bin/python` (or the base Python binary it symlinks to, shown by `readlink -f .venv/bin/python`) so `launchd` can read `chat.db` in the background.

3. **Grant Automation permission for Messages.app**:
   - The first time NewsBot sends an iMessage (`uv run newsbot brief`), macOS pops up *"wants to control Messages"* — click **OK**.

4. **Verify everything with `doctor`**:
   ```bash
   uv run newsbot doctor
   ```
   Confirm `Gemini API key`, `SQLite WAL DB`, `iMessage chat.db`, `osascript / Messages`, and `Playwright` are all **OK**.

---

## 4. Sign Into X & Instagram (One-Time Persistent Sessions)

1. **Dedicated read-only X account**:
   ```bash
   uv run newsbot auth x
   ```
   Sign into your new read-only X account, verify your chronological Following / Lists load, then return to Terminal and press Enter.
   *(Tip: Let the new X account follow your core researchers/lists normally for a day before starting automated polling.)*

2. **Instagram DM read-only relay (optional)**:
   ```bash
   uv run newsbot auth ig
   ```
   Sign in, verify `instagram.com/direct/inbox/` loads, then return to Terminal and press Enter.
   Run a one-shot baseline check:
   ```bash
   uv run newsbot check-ig
   ```
   *(The very first run baselines existing inbox threads without spamming old DMs; all future incoming DMs will relay to iMessage without marking them Seen.)*

---

## 5. Smoke Test & Enable Always-On Background Daemon

```bash
# Test one live collection + Gemini Flash triage
uv run newsbot collect

# Send your first live news brief & discovery brief via iMessage
uv run newsbot brief
uv run newsbot discovery

# Install and start the macOS launchd background daemon
uv run newsbot install-launchd --load-now
```

### Useful Maintenance Commands
- View live logs: `tail -f logs/newsbot.log`
- Restart daemon:
  ```bash
  launchctl unload ~/Library/LaunchAgents/com.newsbot.agent.plist
  launchctl load ~/Library/LaunchAgents/com.newsbot.agent.plist
  ```
- Refresh expired X/IG login: `uv run newsbot auth x` or `uv run newsbot auth ig` (automatically clears the paused `auth_expired` state!).
- Tune preferences anytime by texting NewsBot on iMessage:
  - `"more on 2"` / `"links 1 3"`
  - `"add YouTube @3blue1brown"` / `"add subreddit biohackers"`
  - `"mute IG @noisy_group"` / `"recent IG DMs"`
  - `"less crypto, more Georgia local politics"`
  - `"status"` / `"brief now"` / `"discovery brief now"`
