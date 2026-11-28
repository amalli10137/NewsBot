"""Async RSS / Atom collector for local news, arXiv, science blogs, and newsletters."""

from __future__ import annotations

import logging
import re
from calendar import timegm
from datetime import UTC, datetime
from html import unescape
from html.parser import HTMLParser

import feedparser
import httpx

from newsbot.collectors.base import BaseCollector
from newsbot.config import RssCollectorConfig, RssFeedConfig
from newsbot.db.models import RawItem, utc_now_iso

logger = logging.getLogger("newsbot.collectors.rss")


class _HTMLStripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def get_text(self) -> str:
        raw = " ".join(self._parts)
        return re.sub(r"\s+", " ", unescape(raw)).strip()


def strip_html(html_text: str) -> str:
    if not html_text:
        return ""
    stripper = _HTMLStripper()
    stripper.feed(html_text)
    return stripper.get_text()


def _entry_published_iso(entry: dict) -> str:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        try:
            ts = timegm(parsed)
            return datetime.fromtimestamp(ts, tz=UTC).isoformat()
        except Exception:
            pass
    return utc_now_iso()


class RssCollector(BaseCollector):
    """Collects entries from configured RSS and Atom feeds."""

    name = "rss"

    def __init__(self, cfg: RssCollectorConfig) -> None:
        self.cfg = cfg

    async def collect(self) -> list[RawItem]:
        if not self.cfg.enabled or not self.cfg.feeds:
            return []

        items: list[RawItem] = []
        async with httpx.AsyncClient(
            timeout=20.0,
            follow_redirects=True,
            headers={"User-Agent": "NewsBot/0.1 (+https://github.com/amalli10137/NewsBot)"},
        ) as client:
            for feed_cfg in self.cfg.feeds:
                try:
                    feed_items = await self._fetch_feed(client, feed_cfg)
                    items.extend(feed_items)
                except Exception as exc:
                    logger.warning("RSS feed failed (%s): %s", feed_cfg.name, exc)
        logger.info("RSS collector gathered %d items across %d feeds", len(items), len(self.cfg.feeds))
        return items

    async def _fetch_feed(self, client: httpx.AsyncClient, feed_cfg: RssFeedConfig) -> list[RawItem]:
        resp = await client.get(feed_cfg.url)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.text)
        out: list[RawItem] = []

        for entry in parsed.entries[:25]:
            title = strip_html(str(entry.get("title", "")))
            summary = strip_html(str(entry.get("summary", "") or entry.get("description", "")))
            body = f"{title}\n{summary}".strip() if summary and summary != title else title
            if not body:
                continue

            link = str(entry.get("link", "")).strip()
            ext_id = str(entry.get("id") or entry.get("guid") or link or title[:120]).strip()
            author = str(entry.get("author", "") or feed_cfg.name).strip()

            out.append(
                RawItem(
                    source="rss",
                    external_id=f"{feed_cfg.name}:{ext_id}",
                    canonical_url=link,
                    author_handle=feed_cfg.name.lower().replace(" ", "_"),
                    author_name=author,
                    published_at=_entry_published_iso(entry),
                    text=body[:2500],
                    metadata={
                        "feed_name": feed_cfg.name,
                        "topic_hint": feed_cfg.topic_hint,
                        "tier": feed_cfg.tier,
                    },
                    is_vip=(feed_cfg.tier == 1),
                )
            )
        return out
