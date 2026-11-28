"""Modular source collectors for NewsBot."""

from newsbot.collectors.base import AuthExpiredError, BaseCollector
from newsbot.collectors.reddit import RedditCollector
from newsbot.collectors.rss import RssCollector
from newsbot.collectors.x_playwright import XPlaywrightCollector

__all__ = [
    "AuthExpiredError",
    "BaseCollector",
    "RedditCollector",
    "RssCollector",
    "XPlaywrightCollector",
]
