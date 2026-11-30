"""Playwright-based X (Twitter) collector using GraphQL network interception.

Key design choices:
- Uses an ephemeral persistent browser profile (opened under BROWSER_LOCK and closed
  immediately after scraping) to stay low-RAM on older Intel Mac minis.
- Captures X's own GraphQL timeline JSON responses (HomeLatestTimeline,
  ListLatestTweetsTimeline, etc.) with a semantic DOM fallback if GraphQL yields nothing.
- Strictly read-only (no likes, replies, or follows) with human-like randomized delays.
- Raises AuthExpiredError on login walls so NewsBot pauses cleanly and notifies via iMessage.
"""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

from newsbot.collectors.base import AuthExpiredError, BaseCollector
from newsbot.config import BrowserConfig, XCollectorConfig
from newsbot.db.models import RawItem, utc_now_iso
from newsbot.utils.browser import open_persistent_browser

logger = logging.getLogger("newsbot.collectors.x")

GRAPHQL_TIMELINE_HINTS = (
    "HomeLatestTimeline",
    "HomeTimeline",
    "ListLatestTweetsTimeline",
    "UserTweets",
)

LOGIN_URL_MARKERS = (
    "/i/flow/login",
    "/login",
    "/account/access",
    "/i/flow/consent_flow",
)


def parse_x_timestamp(raw_ts: str | None) -> str:
    """Convert X's RFC-2822 created_at string to UTC ISO-8601."""
    if not raw_ts:
        return utc_now_iso()
    try:
        dt = parsedate_to_datetime(raw_ts)
        return dt.astimezone(UTC).isoformat()
    except Exception:
        return utc_now_iso()


def _unwrap_tweet_result(node: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize Tweet / TweetWithVisibilityResults wrappers into a single dict."""
    if not isinstance(node, dict):
        return None
    if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(
        node.get("tweet"), dict
    ):
        node = node["tweet"]
    if "legacy" in node and ("rest_id" in node or "core" in node):
        return node
    return None


def _extract_tweet_text(tweet_node: dict[str, Any]) -> str:
    """Extract full text, preferring X long-form note_tweet text when present."""
    note = (
        tweet_node.get("note_tweet", {})
        .get("note_tweet_results", {})
        .get("result", {})
        .get("text")
    )
    if note:
        return str(note).strip()
    legacy = tweet_node.get("legacy") or {}
    return str(legacy.get("full_text") or legacy.get("text") or "").strip()


def _extract_author(tweet_node: dict[str, Any]) -> tuple[str, str]:
    user_res = (
        tweet_node.get("core", {})
        .get("user_results", {})
        .get("result", {})
    )
    legacy_user = user_res.get("legacy") or {}
    core_user = user_res.get("core") or {}
    handle = str(
        legacy_user.get("screen_name") or core_user.get("screen_name") or ""
    ).strip()
    name = str(legacy_user.get("name") or core_user.get("name") or handle).strip()
    return handle, name


def extract_tweets_from_graphql(
    payload: Any,
    vip_handles: set[str],
    origin_label: str = "following",
) -> list[RawItem]:
    """Recursively walk an X GraphQL timeline JSON payload and extract RawItems."""
    found: dict[str, RawItem] = {}

    def _walk(obj: Any) -> None:
        if isinstance(obj, list):
            for elem in obj:
                _walk(elem)
            return
        if not isinstance(obj, dict):
            return

        if "tweet_results" in obj and isinstance(obj["tweet_results"], dict):
            result = _unwrap_tweet_result(obj["tweet_results"].get("result") or {})
            if result:
                _record_tweet(result)

        for val in obj.values():
            if isinstance(val, (dict, list)):
                _walk(val)

    def _record_tweet(node: dict[str, Any]) -> None:
        legacy = node.get("legacy") or {}

        # If this is a pure retweet, unwrap the original tweet while recording who boosted it
        rt_result = _unwrap_tweet_result(
            legacy.get("retweeted_status_result", {}).get("result") or {}
        )
        retweeted_by = ""
        if rt_result:
            retweeted_by, _ = _extract_author(node)
            node = rt_result
            legacy = node.get("legacy") or {}

        tweet_id = str(node.get("rest_id") or legacy.get("id_str") or "").strip()
        if not tweet_id or tweet_id in found:
            return

        text = _extract_tweet_text(node)
        if not text:
            return

        handle, name = _extract_author(node)
        quoted_text = ""
        quoted_author_handle = ""
        quoted_node = _unwrap_tweet_result(
            node.get("quoted_status_result", {}).get("result") or {}
        )
        if quoted_node:
            q_handle, _ = _extract_author(quoted_node)
            quoted_author_handle = q_handle
            q_body = _extract_tweet_text(quoted_node)
            if q_body:
                quoted_text = f"@{q_handle}: {q_body}" if q_handle else q_body

        # Expand t.co URLs inside text when entities are present
        for url_ent in (legacy.get("entities") or {}).get("urls") or []:
            short_u = url_ent.get("url")
            exp_u = url_ent.get("expanded_url")
            if short_u and exp_u:
                text = text.replace(short_u, exp_u)

        url = f"https://x.com/{handle}/status/{tweet_id}" if handle else f"https://x.com/i/status/{tweet_id}"
        is_vip = (handle.lower() in vip_handles) or (
            bool(retweeted_by) and retweeted_by.lower() in vip_handles
        )

        found[tweet_id] = RawItem(
            source="x",
            external_id=tweet_id,
            canonical_url=url,
            author_handle=handle,
            author_name=name,
            published_at=parse_x_timestamp(legacy.get("created_at")),
            text=text[:3000],
            quoted_text=quoted_text[:1200],
            engagement={
                "likes": legacy.get("favorite_count", 0),
                "retweets": legacy.get("retweet_count", 0),
                "replies": legacy.get("reply_count", 0),
                "quotes": legacy.get("quote_count", 0),
                "bookmarks": legacy.get("bookmark_count", 0),
            },
            metadata={
                "origin": origin_label,
                "retweeted_by": retweeted_by,
                "quoted_author_handle": quoted_author_handle,
                "conversation_id": legacy.get("conversation_id_str", ""),
            },
            is_vip=is_vip,
        )

    _walk(payload)
    return list(found.values())


class XPlaywrightCollector(BaseCollector):
    """Scrapes X chronological Following feed, Lists, and rotating watched accounts via Playwright."""

    name = "x"

    def __init__(
        self,
        cfg: XCollectorConfig,
        browser_cfg: BrowserConfig,
        store: Any | None = None,
    ) -> None:
        self.cfg = cfg
        self.browser_cfg = browser_cfg
        self.store = store
        self._vip_handles = {h.lower() for h in cfg.vip_handles}

    async def collect(self) -> list[RawItem]:
        if not self.cfg.enabled:
            return []

        due_watched = (
            self.store.get_due_watched_accounts(limit=self.cfg.profiles_per_cycle)
            if self.store and self.cfg.profiles_per_cycle > 0
            else []
        )
        if not self.cfg.scrape_following and not self.cfg.list_urls and not due_watched:
            return []

        collected: dict[str, RawItem] = {}

        async with open_persistent_browser(
            self.browser_cfg,
            self.browser_cfg.x_profile_dir,
        ) as context:
            page = context.pages[0] if context.pages else await context.new_page()

            if self.cfg.scrape_following:
                items = await self._scrape_page(
                    page,
                    url="https://x.com/home",
                    origin_label="following",
                    click_following_tab=True,
                    max_scrolls=self.cfg.max_scrolls,
                )
                for it in items:
                    collected[it.external_id] = it

            for idx, list_url in enumerate(self.cfg.list_urls):
                clean_url = list_url.strip()
                if not clean_url:
                    continue
                await asyncio.sleep(random.uniform(2.0, 4.0))
                items = await self._scrape_page(
                    page,
                    url=clean_url,
                    origin_label=f"list_{idx + 1}",
                    click_following_tab=False,
                    max_scrolls=self.cfg.max_scrolls,
                )
                for it in items:
                    collected[it.external_id] = it

            # Read-only round-robin rotation through auto-discovered & user-watched X profiles
            for acc in due_watched:
                await asyncio.sleep(random.uniform(2.0, 3.8))
                try:
                    items = await self._scrape_page(
                        page,
                        url=f"https://x.com/{acc.handle}",
                        origin_label=f"watched:@{acc.handle}",
                        click_following_tab=False,
                        max_scrolls=1,
                    )
                    for it in items:
                        collected[it.external_id] = it
                    if self.store:
                        self.store.mark_watched_account_scraped(acc.handle)
                except AuthExpiredError:
                    raise
                except Exception as exc:
                    logger.warning("Failed reading watched X profile @%s: %s", acc.handle, exc)
                    if self.store:
                        self.store.mark_watched_account_scraped(acc.handle)

        logger.info(
            "X collector gathered %d unique tweets (including %d watched profile(s))",
            len(collected),
            len(due_watched),
        )
        return list(collected.values())

    async def _scrape_page(
        self,
        page: Any,
        *,
        url: str,
        origin_label: str,
        click_following_tab: bool,
        max_scrolls: int = 3,
    ) -> list[RawItem]:
        captured_payloads: list[Any] = []
        pending_tasks: set[asyncio.Task[None]] = set()

        async def _handle_response(response: Any) -> None:
            try:
                resp_url = response.url
                if "/i/api/graphql/" not in resp_url:
                    return
                if not any(hint in resp_url for hint in GRAPHQL_TIMELINE_HINTS):
                    return
                if response.status == 200:
                    data = await response.json()
                    captured_payloads.append(data)
            except Exception:
                return

        def _on_response(response: Any) -> None:
            task = asyncio.create_task(_handle_response(response))
            pending_tasks.add(task)
            task.add_done_callback(pending_tasks.discard)

        page.on("response", _on_response)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(random.uniform(3.0, 5.0))

            if any(marker in page.url for marker in LOGIN_URL_MARKERS):
                raise AuthExpiredError(
                    "X session expired or requires login. Run `newsbot auth x` to sign back in."
                )

            if click_following_tab:
                try:
                    following_tab = page.get_by_role("tab", name="Following")
                    if await following_tab.count() > 0:
                        await following_tab.first.click(timeout=5_000)
                        await asyncio.sleep(random.uniform(2.5, 4.0))
                except Exception as exc:
                    logger.debug("Could not click Following tab: %s", exc)

            # Gentle human-like scrolling to trigger GraphQL timeline pagination
            for _ in range(max_scrolls):
                scroll_px = random.randint(900, 1500)
                await page.mouse.wheel(0, scroll_px)
                await asyncio.sleep(random.uniform(2.0, 3.8))

            # Drain any in-flight response.json() reads before removing listener/closing page
            if pending_tasks:
                await asyncio.gather(*list(pending_tasks), return_exceptions=True)

            items: dict[str, RawItem] = {}
            for payload in captured_payloads:
                for it in extract_tweets_from_graphql(
                    payload,
                    vip_handles=self._vip_handles,
                    origin_label=origin_label,
                ):
                    items[it.external_id] = it

            if not items:
                logger.warning(
                    "X GraphQL capture returned 0 tweets for %s; falling back to DOM extraction",
                    origin_label,
                )
                dom_items = await self._extract_from_dom(page, origin_label)
                for it in dom_items:
                    items[it.external_id] = it

            return list(items.values())
        finally:
            page.remove_listener("response", _on_response)

    async def _extract_from_dom(self, page: Any, origin_label: str) -> list[RawItem]:
        """Fallback extraction from rendered tweet articles if GraphQL endpoints shift."""
        raw_cards = await page.evaluate(
            """
            () => {
                const articles = Array.from(document.querySelectorAll('article[data-testid="tweet"]'));
                return articles.slice(0, 30).map(art => {
                    const textEl = art.querySelector('[data-testid="tweetText"]');
                    const timeEl = art.querySelector('time');
                    const linkEl = timeEl ? timeEl.closest('a') : null;
                    const href = linkEl ? linkEl.getAttribute('href') : '';
                    return {
                        text: textEl ? textEl.innerText : '',
                        datetime: timeEl ? timeEl.getAttribute('datetime') : '',
                        href: href || ''
                    };
                });
            }
            """
        )
        out: list[RawItem] = []
        for card in raw_cards or []:
            text = str(card.get("text", "")).strip()
            href = str(card.get("href", "")).strip()
            if not text or "/status/" not in href:
                continue
            parts = [p for p in href.split("/") if p]
            if len(parts) < 3:
                continue
            handle = parts[0]
            tweet_id = parts[2]
            out.append(
                RawItem(
                    source="x",
                    external_id=tweet_id,
                    canonical_url=f"https://x.com/{handle}/status/{tweet_id}",
                    author_handle=handle,
                    author_name=handle,
                    published_at=str(card.get("datetime") or utc_now_iso()),
                    text=text[:3000],
                    metadata={"origin": origin_label, "via": "dom_fallback"},
                    is_vip=handle.lower() in self._vip_handles,
                )
            )
        return out
