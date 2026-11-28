"""Async read-only Reddit collector with JSON primary + RSS fallback."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import feedparser
import httpx

from newsbot.collectors.base import BaseCollector
from newsbot.collectors.rss import strip_html
from newsbot.config import RedditCollectorConfig
from newsbot.db.models import RawItem, utc_now_iso

logger = logging.getLogger("newsbot.collectors.reddit")


class RedditCollector(BaseCollector):
    """Collects top/hot discussions from curated subreddits without needing OAuth."""

    name = "reddit"

    def __init__(self, cfg: RedditCollectorConfig) -> None:
        self.cfg = cfg

    async def collect(self) -> list[RawItem]:
        if not self.cfg.enabled or not self.cfg.subreddits:
            return []

        items: list[RawItem] = []
        headers = {"User-Agent": self.cfg.user_agent}
        async with httpx.AsyncClient(
            timeout=20.0, follow_redirects=True, headers=headers
        ) as client:
            for idx, sub in enumerate(self.cfg.subreddits):
                sub_clean = sub.strip().removeprefix("r/").strip("/")
                if not sub_clean:
                    continue
                if idx > 0:
                    await asyncio.sleep(1.2)
                try:
                    sub_items = await self._fetch_subreddit_json(client, sub_clean)
                    items.extend(sub_items)
                except Exception as exc:
                    logger.warning("Reddit JSON failed for r/%s (%s); trying RSS", sub_clean, exc)
                    try:
                        sub_items = await self._fetch_subreddit_rss(client, sub_clean)
                        items.extend(sub_items)
                    except Exception as rss_exc:
                        logger.warning("Reddit RSS also failed for r/%s: %s", sub_clean, rss_exc)

        logger.info(
            "Reddit collector gathered %d items across %d subreddits",
            len(items),
            len(self.cfg.subreddits),
        )
        return items

    async def _fetch_subreddit_json(
        self, client: httpx.AsyncClient, subreddit: str
    ) -> list[RawItem]:
        url = f"https://www.reddit.com/r/{subreddit}/hot.json"
        resp = await client.get(url, params={"limit": self.cfg.posts_per_subreddit, "raw_json": 1})
        resp.raise_for_status()
        payload = resp.json()
        children = payload.get("data", {}).get("children", [])
        out: list[RawItem] = []

        for child in children:
            post = child.get("data") or {}
            if post.get("stickied") or post.get("pinned"):
                continue

            post_id = str(post.get("id", "")).strip()
            title = str(post.get("title", "")).strip()
            if not post_id or not title:
                continue

            selftext = str(post.get("selftext", "")).strip()
            external_url = str(post.get("url", "")).strip()
            permalink = f"https://www.reddit.com{post.get('permalink', '')}"
            created_utc = post.get("created_utc")
            published_at = (
                datetime.fromtimestamp(float(created_utc), tz=UTC).isoformat()
                if created_utc
                else utc_now_iso()
            )

            body = f"[r/{subreddit}] {title}"
            if selftext:
                body += f"\n{selftext[:1200]}"
            elif external_url and "reddit.com" not in external_url:
                body += f"\nLinked: {external_url}"

            out.append(
                RawItem(
                    source="reddit",
                    external_id=post_id,
                    canonical_url=permalink,
                    author_handle=str(post.get("author", "")),
                    author_name=f"r/{subreddit}",
                    published_at=published_at,
                    text=body[:2500],
                    engagement={
                        "score": post.get("score", 0),
                        "num_comments": post.get("num_comments", 0),
                        "upvote_ratio": post.get("upvote_ratio", 0.0),
                    },
                    metadata={
                        "subreddit": subreddit,
                        "linked_url": external_url,
                        "flair": post.get("link_flair_text") or "",
                    },
                )
            )
        return out

    async def _fetch_subreddit_rss(
        self, client: httpx.AsyncClient, subreddit: str
    ) -> list[RawItem]:
        url = f"https://www.reddit.com/r/{subreddit}/hot/.rss"
        resp = await client.get(url)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.text)
        out: list[RawItem] = []

        for entry in parsed.entries[: self.cfg.posts_per_subreddit]:
            title = strip_html(str(entry.get("title", "")))
            summary = strip_html(str(entry.get("summary", "")))
            link = str(entry.get("link", "")).strip()
            ext_id = str(entry.get("id") or link or title[:100])
            if not title:
                continue
            out.append(
                RawItem(
                    source="reddit",
                    external_id=ext_id,
                    canonical_url=link,
                    author_handle=str(entry.get("author", "")).removeprefix("/u/"),
                    author_name=f"r/{subreddit}",
                    published_at=utc_now_iso(),
                    text=f"[r/{subreddit}] {title}\n{summary[:800]}".strip(),
                    metadata={"subreddit": subreddit, "via": "rss"},
                )
            )
        return out
