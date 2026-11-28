"""Zero-auth YouTube educational channel release collector via official Atom RSS feeds."""

from __future__ import annotations

import logging
import re
from calendar import timegm
from datetime import UTC, datetime

import feedparser
import httpx

from newsbot.collectors.base import BaseCollector
from newsbot.config import YouTubeChannelConfig, YouTubeCollectorConfig
from newsbot.db.models import RawItem, utc_now_iso

logger = logging.getLogger("newsbot.collectors.youtube")

YOUTUBE_RSS_TEMPLATE = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
CHANNEL_ID_RE = re.compile(r"(UC[a-zA-Z0-9_-]{22})")


async def resolve_youtube_channel_id(handle_or_url: str) -> tuple[str, str] | None:
    """Resolve a YouTube @handle, URL, or UC... ID into (channel_name, channel_id)."""
    raw = handle_or_url.strip()
    if not raw:
        return None

    direct = CHANNEL_ID_RE.fullmatch(raw)
    if direct:
        return raw, direct.group(1)

    if raw.startswith("http://") or raw.startswith("https://"):
        url = raw
    else:
        handle = raw if raw.startswith("@") else f"@{raw}"
        url = f"https://www.youtube.com/{handle}"

    try:
        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            html = resp.text

        # Look for canonical externalId or channelId in YouTube initial JSON / meta tags
        match = (
            re.search(r'"externalId"\s*:\s*"(UC[a-zA-Z0-9_-]{22})"', html)
            or re.search(r'itemprop="identifier"\s+content="(UC[a-zA-Z0-9_-]{22})"', html)
            or re.search(r'"channelId"\s*:\s*"(UC[a-zA-Z0-9_-]{22})"', html)
        )
        if not match:
            return None
        channel_id = match.group(1)

        title_match = re.search(r'<meta property="og:title" content="([^"]+)"', html)
        name = title_match.group(1).strip() if title_match else raw.lstrip("@")
        return name, channel_id
    except Exception as exc:
        logger.warning("Could not resolve YouTube channel '%s': %s", handle_or_url, exc)
        return None


def parse_youtube_feed_xml(
    xml_text: str,
    channel: YouTubeChannelConfig,
    max_videos: int = 3,
) -> list[RawItem]:
    """Parse a YouTube channel Atom feed into RawItem records."""
    parsed = feedparser.parse(xml_text)
    out: list[RawItem] = []

    for entry in parsed.entries[:max_videos]:
        title = str(entry.get("title", "")).strip()
        if not title:
            continue

        video_id = str(entry.get("yt_videoid") or entry.get("id") or "").strip()
        link = str(entry.get("link") or f"https://www.youtube.com/watch?v={video_id}").strip()
        description = str(entry.get("summary") or entry.get("media_description") or "").strip()

        pub_struct = entry.get("published_parsed") or entry.get("updated_parsed")
        if pub_struct:
            try:
                published_at = datetime.fromtimestamp(timegm(pub_struct), tz=UTC).isoformat()
            except Exception:
                published_at = utc_now_iso()
        else:
            published_at = utc_now_iso()

        body = f"[YouTube — {channel.name}] {title}"
        if description:
            body += f"\n{description[:1200]}"

        out.append(
            RawItem(
                source="youtube",
                external_id=video_id or link,
                canonical_url=link,
                author_handle=channel.name.lower().replace(" ", "_"),
                author_name=channel.name,
                published_at=published_at,
                text=body[:2500],
                metadata={
                    "channel_name": channel.name,
                    "channel_id": channel.channel_id,
                    "topic_hint": channel.topic_hint,
                    "is_youtube_release": True,
                },
                is_vip=True,
            )
        )
    return out


class YouTubeCollector(BaseCollector):
    """Polls official YouTube channel RSS feeds for educational & curiosity releases."""

    name = "youtube"

    def __init__(self, cfg: YouTubeCollectorConfig) -> None:
        self.cfg = cfg

    async def collect(self) -> list[RawItem]:
        if not self.cfg.enabled or not self.cfg.channels:
            return []

        items: list[RawItem] = []
        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": "NewsBot/0.1"},
        ) as client:
            for channel in self.cfg.channels:
                url = YOUTUBE_RSS_TEMPLATE.format(channel_id=channel.channel_id.strip())
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    items.extend(
                        parse_youtube_feed_xml(
                            resp.text,
                            channel=channel,
                            max_videos=self.cfg.max_videos_per_channel,
                        )
                    )
                except Exception as exc:
                    logger.warning("YouTube RSS failed for %s: %s", channel.name, exc)

        logger.info(
            "YouTube collector gathered %d recent videos across %d channels",
            len(items),
            len(self.cfg.channels),
        )
        return items
