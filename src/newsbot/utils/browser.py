"""Serialized, ephemeral persistent Playwright browser helper.

Designed specifically for low-RAM older Intel Mac minis:
- Uses a global asyncio.Lock so only one browser instance runs at a time.
- Launches persistent user-data-dir profile, yields the context, and always closes it.
- Supports chromium/firefox/webkit + optional custom executable_path (for macOS 12 fallback).
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from newsbot.config import BrowserConfig

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

logger = logging.getLogger("newsbot.browser")

# Global serialization lock: guarantees X and Instagram collectors never run 2 browsers at once.
BROWSER_LOCK = asyncio.Lock()

LOCAL_NODE_COMPAT_PATH = Path("data/node/bin/node")


def ensure_playwright_node_compat() -> str | None:
    """Use local macOS-12-compatible Node 20 binary if present (avoids libc++ dyld crash on Monterey)."""
    existing = os.environ.get("PLAYWRIGHT_NODEJS_PATH")
    if existing:
        return existing
    if LOCAL_NODE_COMPAT_PATH.is_file():
        resolved = str(LOCAL_NODE_COMPAT_PATH.resolve())
        os.environ["PLAYWRIGHT_NODEJS_PATH"] = resolved
        logger.debug("Using local Playwright Node.js runtime: %s", resolved)
        return resolved
    return None


@asynccontextmanager
async def open_persistent_browser(
    browser_cfg: BrowserConfig,
    profile_dir: str | Path,
    *,
    headless: bool | None = None,
) -> AsyncIterator[BrowserContext]:
    """Open a Playwright persistent context under BROWSER_LOCK and close cleanly on exit."""
    ensure_playwright_node_compat()
    from playwright.async_api import async_playwright

    profile_path = Path(profile_dir).expanduser().resolve()
    profile_path.mkdir(parents=True, exist_ok=True)
    use_headless = browser_cfg.headless if headless is None else headless

    async with BROWSER_LOCK, async_playwright() as p:
        launcher = getattr(p, browser_cfg.engine)
        launch_kwargs: dict = {
            "user_data_dir": str(profile_path),
            "headless": use_headless,
            "viewport": {"width": 1280, "height": 900},
        }
        if browser_cfg.executable_path:
            launch_kwargs["executable_path"] = browser_cfg.executable_path
        if browser_cfg.engine == "chromium":
            launch_kwargs["args"] = [
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ]

        logger.debug(
            "Launching %s persistent context (headless=%s, profile=%s)",
            browser_cfg.engine,
            use_headless,
            profile_path,
        )
        context = await launcher.launch_persistent_context(**launch_kwargs)
        try:
            yield context
        finally:
            await context.close()
            logger.debug("Closed %s persistent context", browser_cfg.engine)
