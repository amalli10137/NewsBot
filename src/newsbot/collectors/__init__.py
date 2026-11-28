"""Modular source collectors for NewsBot."""

from newsbot.collectors.base import AuthExpiredError, BaseCollector
from newsbot.collectors.hackernews import HackerNewsCollector
from newsbot.collectors.ig_dm import (
    InstagramDmCollector,
    format_ig_dm_relay,
    parse_ig_inbox_payload,
)
from newsbot.collectors.reddit import RedditCollector
from newsbot.collectors.rss import RssCollector
from newsbot.collectors.x_playwright import XPlaywrightCollector
from newsbot.collectors.youtube import YouTubeCollector, resolve_youtube_channel_id

__all__ = [
    "AuthExpiredError",
    "BaseCollector",
    "HackerNewsCollector",
    "InstagramDmCollector",
    "RedditCollector",
    "RssCollector",
    "XPlaywrightCollector",
    "YouTubeCollector",
    "format_ig_dm_relay",
    "parse_ig_inbox_payload",
    "resolve_youtube_channel_id",
]
