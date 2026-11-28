"""Zero-auth Hacker News collector for deep science, AI, math, and curiosity essays."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from newsbot.collectors.base import BaseCollector
from newsbot.config import HackerNewsCollectorConfig
from newsbot.db.models import RawItem, utc_now_iso

logger = logging.getLogger("newsbot.collectors.hackernews")

HN_TOP_STORIES_URL = "https://hacker-news.firebaseio.com/v0/topstories.json"
HN_ITEM_URL = "https://hacker-news.firebaseio.com/v0/item/{item_id}.json"


def parse_hn_story(story: dict[str, Any], min_score: int = 120) -> RawItem | None:
    """Convert a Hacker News API item dict to a RawItem if it meets score criteria."""
    if not isinstance(story, dict) or story.get("type") != "story":
        return None
    if story.get("dead") or story.get("deleted"):
        return None

    score = int(story.get("score") or 0)
    if score < min_score:
        return None

    story_id = str(story.get("id") or "").strip()
    title = str(story.get("title") or "").strip()
    if not story_id or not title:
        return None

    hn_url = f"https://news.ycombinator.com/item?id={story_id}"
    target_url = str(story.get("url") or hn_url).strip()
    ts = story.get("time")
    published_at = (
        datetime.fromtimestamp(float(ts), tz=UTC).isoformat() if ts else utc_now_iso()
    )

    body = f"[Hacker News] {title}"
    if story.get("text"):
        body += f"\n{str(story['text'])[:800]}"

    return RawItem(
        source="hackernews",
        external_id=story_id,
        canonical_url=target_url,
        author_handle=str(story.get("by") or "hn"),
        author_name="Hacker News",
        published_at=published_at,
        text=body[:2500],
        engagement={
            "score": score,
            "descendants": int(story.get("descendants") or 0),
        },
        metadata={
            "hn_discussion_url": hn_url,
            "topic_hint": "discovery",
        },
    )


class HackerNewsCollector(BaseCollector):
    """Fetches high-signal Hacker News stories for science, AI, and curiosity discovery."""

    name = "hackernews"

    def __init__(self, cfg: HackerNewsCollectorConfig) -> None:
        self.cfg = cfg

    async def collect(self) -> list[RawItem]:
        if not self.cfg.enabled:
            return []

        sem = asyncio.Semaphore(8)
        items: list[RawItem] = []

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(HN_TOP_STORIES_URL)
            resp.raise_for_status()
            story_ids: list[int] = (resp.json() or [])[: self.cfg.max_stories * 2]

            async def _fetch_one(sid: int) -> RawItem | None:
                async with sem:
                    try:
                        r = await client.get(HN_ITEM_URL.format(item_id=sid))
                        r.raise_for_status()
                        return parse_hn_story(r.json() or {}, min_score=self.cfg.min_score)
                    except Exception:
                        return None

            results = await asyncio.gather(*(_fetch_one(sid) for sid in story_ids))
            for raw in results:
                if raw is not None:
                    items.append(raw)
                if len(items) >= self.cfg.max_stories:
                    break

        logger.info("Hacker News collector gathered %d stories (score>=%d)", len(items), self.cfg.min_score)
        return items
