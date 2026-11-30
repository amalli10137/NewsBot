"""Domain models for NewsBot ingestion, curation, clustering, and briefs."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class RawItem(BaseModel):
    id: int | None = None
    source: str  # "x", "reddit", "rss", "youtube", "ig_dm"
    external_id: str
    canonical_url: str = ""
    author_handle: str = ""
    author_name: str = ""
    published_at: str = Field(default_factory=utc_now_iso)
    text: str
    quoted_text: str = ""
    engagement: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    is_vip: bool = False
    ingested_at: str = Field(default_factory=utc_now_iso)


class ItemAnalysis(BaseModel):
    item_id: int
    topic: str  # "ai", "global_politics", "local_politics", "science_math", "discovery", "noise"
    importance_score: float = Field(ge=0.0, le=10.0)
    breaking_score: float = Field(ge=0.0, le=10.0)
    novelty_score: float = Field(ge=0.0, le=10.0)
    one_line_summary: str
    why_it_matters: str = ""
    insider_quote: str = ""
    event_label: str = ""
    cluster_id: int | None = None
    embedding: list[float] | None = None


class StoryCluster(BaseModel):
    id: int
    headline: str
    topic: str
    summary: str
    max_importance: float
    max_breaking: float
    weighted_score: float
    source_count: int
    unique_authors: int
    has_vip_source: bool
    created_at: str
    updated_at: str
    alerted_at: str | None = None
    last_brief_id: int | None = None
    centroid: list[float] | None = None


class BriefItem(BaseModel):
    item_number: int
    cluster_id: int | None = None
    topic: str
    headline: str
    summary: str
    urls: list[str] = Field(default_factory=list)


class BriefRecord(BaseModel):
    id: int
    brief_type: str  # "morning", "evening", "breaking", "discovery", "on_demand"
    created_at: str
    content_text: str
    items: list[BriefItem] = Field(default_factory=list)


class CollectorHealth(BaseModel):
    collector_name: str
    last_run_at: str | None = None
    last_success_at: str | None = None
    consecutive_failures: int = 0
    status: str = "never_run"  # "ok", "error", "auth_expired", "never_run"
    last_error: str | None = None


class InstagramDmMessage(BaseModel):
    thread_id: str
    item_id: str
    sender_username: str
    sender_name: str = ""
    thread_title: str = ""
    is_group: bool = False
    item_type: str = "text"  # "text", "media", "reel_share", "link", "voice_media", etc.
    text: str
    timestamp_iso: str = Field(default_factory=utc_now_iso)
    relayed_at: str | None = None


class WatchedAccount(BaseModel):
    handle: str
    origin: str = "auto_discovered"  # "auto_discovered", "user_added", "vip"
    status: str = "watching"  # "watching", "muted", "pruned"
    reason: str = ""
    topic: str = "general"
    posts_seen: int = 0
    high_signal_posts: int = 0
    avg_importance: float = 0.0
    discovered_at: str = Field(default_factory=utc_now_iso)
    last_scraped_at: str | None = None
