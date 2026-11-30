"""NewsBot CLI: interactive setup wizard, doctor diagnostics, browser auth, IG DM check, discovery, chat, and daemon."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import platform
import shutil
import subprocess
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from newsbot.config import RssFeedConfig, load_config, save_config
from newsbot.db.store import NewsBotStore
from newsbot.imessage.reader import IMessageReader
from newsbot.main import NewsBotDaemon
from newsbot.utils.browser import ensure_playwright_node_compat, open_persistent_browser
from newsbot.utils.logging import setup_logging

app = typer.Typer(
    name="newsbot",
    help="Always-on personal Mac mini news, IG DM relay & discovery agent delivered via iMessage.",
    no_args_is_help=True,
)
console = Console()


def _write_env_file(api_key: str, config_path: str = "config/local.yaml") -> Path:
    env_path = Path(".env")
    lines = [
        f"GEMINI_API_KEY={api_key}",
        f"NEWSBOT_CONFIG={config_path}",
        "NEWSBOT_DB_PATH=data/newsbot.db",
    ]
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(env_path, 0o600)
    return env_path


@app.command()
def setup(
    config_path: str = typer.Option("config/local.yaml", help="Destination YAML config path."),
) -> None:
    """Interactive setup wizard — writes gitignored .env and config/local.yaml."""
    console.print(
        Panel.fit(
            "[bold cyan]NewsBot Interactive Setup[/bold cyan]\n"
            "All personal details are saved locally to gitignored .env and config/local.yaml."
        )
    )

    existing = (
        load_config(config_path)
        if Path(config_path).exists()
        else load_config("config/example.yaml")
    )

    api_key_default = existing.gemini_api_key or ""
    api_key = Prompt.ask(
        "Gemini API key (from aistudio.google.com)",
        default=api_key_default if api_key_default else None,
        password=True,
    )

    handle = Prompt.ask(
        "Your iMessage handle (phone +1XXXXXXXXXX or Apple ID email)",
        default=existing.user.imessage_handle,
    )
    timezone = Prompt.ask("IANA Timezone", default=existing.user.timezone)
    local_region = Prompt.ask(
        "Local city / state for local politics coverage",
        default=existing.user.local_region,
    )
    morning_brief = Prompt.ask(
        "Morning brief time (HH:MM, 24h)", default=existing.schedule.morning_brief
    )
    evening_brief = Prompt.ask(
        "Evening brief time (HH:MM, 24h)", default=existing.schedule.evening_brief
    )
    discovery_enabled = Confirm.ask(
        "Enable daily 'You May Find This Interesting' discovery & YouTube brief?",
        default=existing.discovery.enabled,
    )
    discovery_brief = existing.schedule.discovery_brief
    if discovery_enabled:
        discovery_brief = Prompt.ask(
            "Daily discovery brief time (HH:MM, 24h)",
            default=existing.schedule.discovery_brief,
        )

    quiet_start = Prompt.ask("Quiet hours start (HH:MM)", default=existing.schedule.quiet_hours_start)
    quiet_end = Prompt.ask("Quiet hours end (HH:MM)", default=existing.schedule.quiet_hours_end)

    engine = Prompt.ask(
        "Playwright browser engine (use 'firefox' if on older macOS 12 Intel Mac mini)",
        choices=["chromium", "firefox", "webkit"],
        default=existing.browser.engine,
    )
    dry_run = Confirm.ask(
        "Start in iMessage dry-run mode (print briefs to terminal instead of Messages.app)?",
        default=True,
    )

    ig_enabled = Confirm.ask(
        "Enable read-only Instagram DM relay (you will sign in with `newsbot auth ig`)?",
        default=existing.collectors.instagram_dm.enabled,
    )

    vip_raw = Prompt.ask(
        "Optional VIP X handles (comma-separated, without @, e.g. karpathy,sama)",
        default=",".join(existing.collectors.x.vip_handles),
    )
    list_raw = Prompt.ask(
        "Optional X List URLs (comma-separated)",
        default=",".join(existing.collectors.x.list_urls),
    )
    subs_raw = Prompt.ask(
        "Reddit subreddits (comma-separated)",
        default=",".join(existing.collectors.reddit.subreddits),
    )
    local_rss_url = Prompt.ask(
        "Optional local news RSS feed URL (leave blank to skip for now)",
        default="",
    )

    cfg = existing.model_copy(deep=True)
    cfg.user.imessage_handle = handle.strip()
    cfg.user.timezone = timezone.strip()
    cfg.user.local_region = local_region.strip()
    cfg.schedule.morning_brief = morning_brief.strip()
    cfg.schedule.evening_brief = evening_brief.strip()
    cfg.schedule.discovery_brief = discovery_brief.strip()
    cfg.schedule.quiet_hours_start = quiet_start.strip()
    cfg.schedule.quiet_hours_end = quiet_end.strip()
    cfg.discovery.enabled = discovery_enabled
    cfg.browser.engine = engine  # type: ignore[assignment]
    cfg.imessage.dry_run = dry_run
    cfg.collectors.instagram_dm.enabled = ig_enabled
    cfg.collectors.x.vip_handles = [
        h.strip().lstrip("@").lower() for h in vip_raw.split(",") if h.strip()
    ]
    cfg.collectors.x.list_urls = [u.strip() for u in list_raw.split(",") if u.strip()]
    cfg.collectors.reddit.subreddits = [
        s.strip().removeprefix("r/") for s in subs_raw.split(",") if s.strip()
    ]
    if local_rss_url.strip():
        cfg.collectors.rss.feeds.append(
            RssFeedConfig(
                name=f"Local News ({local_region})",
                url=local_rss_url.strip(),
                topic_hint="local_politics",
                tier=1,
            )
        )

    env_path = _write_env_file(api_key.strip(), config_path=config_path)
    saved_cfg = save_config(cfg, path=config_path)

    console.print(f"\n[green]✓[/green] Wrote secrets to [bold]{env_path}[/bold] (chmod 600)")
    console.print(f"[green]✓[/green] Wrote personal config to [bold]{saved_cfg}[/bold]")
    console.print("\nNext steps:")
    console.print(f"  1. Install browser binaries: [cyan]uv run playwright install {engine}[/cyan]")
    console.print("  2. Run diagnostics:          [cyan]uv run newsbot doctor[/cyan]")
    console.print("  3. Sign into read-only X:    [cyan]uv run newsbot auth x[/cyan]")
    if ig_enabled:
        console.print("  4. Sign into Instagram DMs:  [cyan]uv run newsbot auth ig[/cyan]")
    console.print("  5. Test a live cycle:        [cyan]uv run newsbot collect && uv run newsbot brief --dry-run[/cyan]")


@app.command()
def doctor(
    config_path: str | None = typer.Option(None, help="Path to config YAML."),
) -> None:
    """Verify macOS environment, permissions, API key, database, and Playwright readiness."""
    cfg = load_config(config_path)
    table = Table(title="NewsBot Preflight Diagnostics")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    mac_ver = platform.mac_ver()[0] or platform.system()
    table.add_row(
        "System",
        "[green]OK[/green]",
        f"macOS {mac_ver} ({platform.machine()}) / Python {platform.python_version()}",
    )
    table.add_row(
        "Config file",
        "[green]OK[/green]" if cfg.config_path.exists() else "[yellow]TEMPLATE[/yellow]",
        str(cfg.config_path)
        if cfg.config_path.exists()
        else "Using config/example.yaml — run `newsbot setup`",
    )
    table.add_row(
        "Gemini API key",
        "[green]OK[/green]" if cfg.gemini_api_key else "[red]MISSING[/red]",
        "Configured in environment/.env"
        if cfg.gemini_api_key
        else "Set GEMINI_API_KEY via `newsbot setup`",
    )

    try:
        store = NewsBotStore(cfg.db_path)
        stats = store.get_stats()
        table.add_row(
            "SQLite WAL DB",
            "[green]OK[/green]",
            f"{cfg.db_path} ({stats['raw_items']} items, {stats['story_clusters']} clusters, {stats['ig_messages']} IG DMs)",
        )
    except Exception as exc:
        table.add_row("SQLite WAL DB", "[red]FAIL[/red]", str(exc))
        store = None

    if store:
        reader = IMessageReader(
            cfg.imessage.resolved_chat_db_path, cfg.user.imessage_handle, store
        )
        ok, msg = reader.check_access()
        table.add_row("iMessage chat.db", "[green]OK[/green]" if ok else "[yellow]WARN[/yellow]", msg)
        store.close()

    osascript_bin = shutil.which("osascript")
    table.add_row(
        "osascript / Messages",
        "[green]OK[/green]" if osascript_bin else "[red]MISSING[/red]",
        f"{osascript_bin} (dry_run={cfg.imessage.dry_run})" if osascript_bin else "Not on macOS",
    )

    pw_ok = False
    pw_msg = ""
    try:
        ensure_playwright_node_compat()
        from playwright._impl._driver import compute_driver_executable

        node_bin, _ = compute_driver_executable()
        proc = subprocess.run(
            [node_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            pw_ok = True
            node_ver = proc.stdout.strip()
            pw_msg = f"engine={cfg.browser.engine}, node={node_ver} ({node_bin})"
            if cfg.browser.executable_path:
                pw_msg += f", exec={cfg.browser.executable_path}"
        else:
            err = (proc.stderr or proc.stdout).strip().splitlines()[:2]
            pw_msg = f"Node driver crashed ({' | '.join(err)}). On macOS 12 install Node 20 into data/node."
    except Exception as exc:
        pw_msg = str(exc)
    table.add_row("Playwright", "[green]OK[/green]" if pw_ok else "[red]FAIL[/red]", pw_msg)

    ig_profile_exists = Path(cfg.browser.ig_profile_dir).exists()
    table.add_row(
        "Instagram DM Relay",
        "[green]ENABLED[/green]" if cfg.collectors.instagram_dm.enabled else "[dim]OFF[/dim]",
        f"profile={'present' if ig_profile_exists else 'not logged in yet'} ({cfg.browser.ig_profile_dir})",
    )
    table.add_row(
        "Discovery & YouTube",
        "[green]ENABLED[/green]" if cfg.discovery.enabled else "[dim]OFF[/dim]",
        f"daily @ {cfg.schedule.discovery_brief}, {len(cfg.collectors.youtube.channels)} YouTube channel(s)",
    )

    console.print(table)


@app.command()
def auth(
    platform_name: str = typer.Argument(..., help="Platform to authenticate: 'x' or 'ig'."),
    config_path: str | None = typer.Option(None, help="Path to config YAML."),
) -> None:
    """Open a headed persistent Playwright window to sign into your dedicated X or Instagram account."""
    target = platform_name.strip().lower()
    if target not in ("x", "ig"):
        raise typer.BadParameter("Platform must be 'x' or 'ig'.")

    cfg = load_config(config_path)
    profile_dir = cfg.browser.x_profile_dir if target == "x" else cfg.browser.ig_profile_dir
    start_url = (
        "https://x.com/i/flow/login"
        if target == "x"
        else "https://www.instagram.com/accounts/login/"
    )

    async def _interactive_login() -> None:
        console.print(
            f"[cyan]Opening persistent {cfg.browser.engine} window at {start_url}...[/cyan]"
        )
        console.print(
            "Sign in inside the browser window, verify your feed/inbox loads, then return here and press Enter."
        )
        async with open_persistent_browser(cfg.browser, profile_dir, headless=False) as context:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(start_url, wait_until="domcontentloaded")
            await asyncio.to_thread(
                input,
                "\nPress Enter once you are signed in to save the session and close the browser... ",
            )

    asyncio.run(_interactive_login())

    collector_key = "x" if target == "x" else "instagram_dm"
    store = NewsBotStore(cfg.db_path)
    store.record_collector_run(collector_key, status="ok")
    store.close()
    console.print(f"[green]✓[/green] Saved persistent session for '{target}' in {profile_dir}")


@app.command()
def collect(
    config_path: str | None = typer.Option(None, help="Path to config YAML."),
    no_breaking: bool = typer.Option(
        False, help="Skip sending breaking alerts during this manual run."
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run one collection (X, Reddit, RSS, YouTube, HN), Gemini Flash triage, and breaking-news pass."""
    setup_logging(level=logging.DEBUG if verbose else logging.INFO)
    cfg = load_config(config_path)
    daemon = NewsBotDaemon(cfg)
    try:
        summary = asyncio.run(daemon.run_collect_and_triage_once(send_breaking=not no_breaking))
        console.print(f"[green]✓[/green] Collection & triage complete: {summary}")
    finally:
        daemon.close()


@app.command("check-ig")
def check_ig(
    config_path: str | None = typer.Option(None, help="Path to config YAML."),
    dry_run: bool = typer.Option(False, help="Print relays to terminal instead of sending via iMessage."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run one read-only Instagram DM inbox check and relay unseen messages."""
    setup_logging(level=logging.DEBUG if verbose else logging.INFO)
    cfg = load_config(config_path)
    cfg.collectors.instagram_dm.enabled = True
    if dry_run:
        cfg.imessage.dry_run = True
    daemon = NewsBotDaemon(cfg)
    try:
        res = asyncio.run(daemon.run_ig_dm_relay_once())
        console.print(f"[green]✓[/green] Instagram DM check complete: {res}")
    finally:
        daemon.close()


@app.command()
def brief(
    brief_type: str = typer.Option("on_demand", help="morning, evening, discovery, or on_demand"),
    since_hours: int = typer.Option(18, help="Lookback window in hours."),
    include_briefed: bool = typer.Option(
        False, help="Include clusters already covered in an earlier brief."
    ),
    dry_run: bool = typer.Option(
        False, help="Print to terminal instead of sending via iMessage."
    ),
    config_path: str | None = typer.Option(None, help="Path to config YAML."),
) -> None:
    """Synthesize and send (or preview) a news or discovery brief immediately."""
    setup_logging()
    cfg = load_config(config_path)
    if dry_run:
        cfg.imessage.dry_run = True
    daemon = NewsBotDaemon(cfg)
    try:
        text = asyncio.run(
            daemon.send_brief_now(
                brief_type=brief_type,
                since_hours=since_hours,
                include_already_briefed=include_briefed,
            )
        )
        if not text:
            console.print(
                "[yellow]No eligible story clusters found yet. Run `newsbot collect` first.[/yellow]"
            )
    finally:
        daemon.close()


@app.command()
def discovery(
    since_hours: int = typer.Option(36, help="Lookback window in hours."),
    include_briefed: bool = typer.Option(False, help="Include items already briefed."),
    dry_run: bool = typer.Option(False, help="Print to terminal instead of sending via iMessage."),
    config_path: str | None = typer.Option(None, help="Path to config YAML."),
) -> None:
    """Generate and send (or preview) the 'You May Find This Interesting' discovery brief."""
    brief(
        brief_type="discovery",
        since_hours=since_hours,
        include_briefed=include_briefed,
        dry_run=dry_run,
        config_path=config_path,
    )


@app.command()
def chat(
    config_path: str | None = typer.Option(None, help="Path to config YAML."),
) -> None:
    """Interactive terminal chat REPL using the exact same agent & tools as iMessage."""
    setup_logging(level=logging.WARNING)
    cfg = load_config(config_path)
    cfg.imessage.dry_run = True
    daemon = NewsBotDaemon(cfg)

    console.print(
        Panel.fit(
            "[bold cyan]NewsBot Interactive Terminal Chat[/bold cyan]\n"
            "Just talk naturally — no commands needed (type 'quit' to exit)."
        )
    )
    try:
        while True:
            try:
                user_msg = console.input("[bold green]You>[/bold green] ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not user_msg:
                continue
            if user_msg.lower() in ("quit", "exit", ":q"):
                break
            reply = asyncio.run(daemon.chat_agent.reply(user_msg, sender_handle="terminal"))
            console.print(f"\n[bold cyan]NewsBot>[/bold cyan] {reply}\n")
    finally:
        daemon.close()


@app.command()
def run(
    config_path: str | None = typer.Option(None, help="Path to config YAML."),
    dry_run: bool = typer.Option(False, help="Force iMessage dry-run mode."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Run the always-on NewsBot daemon."""
    setup_logging(level=logging.DEBUG if verbose else logging.INFO)
    cfg = load_config(config_path)
    if dry_run:
        cfg.imessage.dry_run = True
    daemon = NewsBotDaemon(cfg)
    asyncio.run(daemon.run_forever())


@app.command("install-launchd")
def install_launchd(
    load_now: bool = typer.Option(False, help="Also call launchctl load immediately."),
) -> None:
    """Generate ~/Library/LaunchAgents/com.newsbot.agent.plist for this Mac mini."""
    repo_root = Path.cwd().resolve()
    tmpl_path = repo_root / "scripts" / "com.newsbot.agent.plist.tmpl"
    if not tmpl_path.exists():
        raise typer.BadParameter(f"Template not found at {tmpl_path}")

    venv_bin = repo_root / ".venv" / "bin" / "newsbot"
    newsbot_bin = str(venv_bin if venv_bin.exists() else (shutil.which("newsbot") or venv_bin))
    logs_dir = repo_root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    rendered = (
        tmpl_path.read_text(encoding="utf-8")
        .replace("__NEWSBOT_BIN__", newsbot_bin)
        .replace("__WORKING_DIR__", str(repo_root))
        .replace("__LOGS_DIR__", str(logs_dir))
    )

    dest = Path.home() / "Library" / "LaunchAgents" / "com.newsbot.agent.plist"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(rendered, encoding="utf-8")
    console.print(f"[green]✓[/green] Wrote launchd agent plist to [bold]{dest}[/bold]")

    if load_now:
        subprocess.run(["launchctl", "unload", str(dest)], check=False)
        subprocess.run(["launchctl", "load", str(dest)], check=True)
        console.print("[green]✓[/green] Loaded com.newsbot.agent via launchctl")
    else:
        console.print(f"To enable on login, run:\n  [cyan]launchctl load {dest}[/cyan]")


if __name__ == "__main__":
    app()
