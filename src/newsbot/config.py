"""Pydantic configuration loader for NewsBot."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator


class UserConfig(BaseModel):
    imessage_handle: str = "+15551234567"
    timezone: str = "America/New_York"
    local_region: str = "United States"
    interest_notes: str = (
        "High priority on frontier AI lab news, researcher commentary, major global and "
        "local political developments, and notable breakthroughs in science and math."
    )
    discovery_notes: str = (
        "Deep educational videos (math, physics, CS, AI), thought-provoking essays on "
        "politics, philosophy, science, and evidence-based biohacking/health."
    )

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        ZoneInfo(v)
        return v

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


ThinkingLevel = Literal["minimal", "low", "medium", "high", "xhigh"]


class ScheduleConfig(BaseModel):
    morning_brief: str = "07:30"
    evening_brief: str = "18:30"
    discovery_brief: str = "12:30"
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "07:00"
    poll_interval_minutes: int = Field(default=20, ge=2, le=180)
    overnight_poll_interval_minutes: int = Field(default=45, ge=5, le=240)
    ig_poll_interval_minutes: int = Field(default=6, ge=2, le=120)
    imessage_poll_seconds: float = Field(default=2.0, ge=0.5, le=30.0)


class ModelsConfig(BaseModel):
    triage_model: str = "gemini-4-hydrogen"
    triage_thinking_level: ThinkingLevel = "low"
    brief_model: str = "gemini-4-hydrogen"
    brief_thinking_level: ThinkingLevel = "medium"
    chat_model: str = "gemini-4-hydrogen"
    chat_thinking_level: ThinkingLevel = "medium"
    embedding_model: str = "gemini-embedding-001"


class BreakingConfig(BaseModel):
    enabled: bool = True
    min_breaking_score: float = Field(default=8.5, ge=0.0, le=10.0)
    vip_min_breaking_score: float = Field(default=8.0, ge=0.0, le=10.0)
    emergency_quiet_hours_score: float = Field(default=9.5, ge=0.0, le=10.0)
    min_corroborating_sources: int = Field(default=2, ge=1)
    corroboration_window_minutes: int = Field(default=30, ge=5, le=180)


class DiscoveryConfig(BaseModel):
    enabled: bool = True
    max_items_per_brief: int = Field(default=5, ge=1, le=12)
    min_novelty_score: float = Field(default=6.5, ge=0.0, le=10.0)


class BrowserConfig(BaseModel):
    engine: Literal["chromium", "firefox", "webkit"] = "chromium"
    executable_path: str | None = None
    headless: bool = True
    x_profile_dir: str = "data/browser_profile/x"
    ig_profile_dir: str = "data/browser_profile/instagram"


class XCollectorConfig(BaseModel):
    enabled: bool = True
    scrape_following: bool = True
    list_urls: list[str] = Field(default_factory=list)
    max_scrolls: int = Field(default=3, ge=1, le=15)
    vip_handles: list[str] = Field(default_factory=list)
    auto_discover_accounts: bool = True
    max_auto_watched_accounts: int = Field(default=20, ge=0, le=60)
    profiles_per_cycle: int = Field(default=4, ge=0, le=10)

    @field_validator("vip_handles")
    @classmethod
    def normalize_handles(cls, handles: list[str]) -> list[str]:
        return [h.strip().lstrip("@").lower() for h in handles if h.strip()]


class InstagramDmConfig(BaseModel):
    enabled: bool = False
    relay_group_chats: bool = False
    relay_during_quiet_hours: bool = False
    muted_senders: list[str] = Field(default_factory=list)
    max_threads_to_check: int = Field(default=20, ge=1, le=50)

    @field_validator("muted_senders")
    @classmethod
    def normalize_muted(cls, handles: list[str]) -> list[str]:
        return [h.strip().lstrip("@").lower() for h in handles if h.strip()]


class RedditCollectorConfig(BaseModel):
    enabled: bool = True
    subreddits: list[str] = Field(
        default_factory=lambda: ["MachineLearning", "LocalLLaMA", "science", "geopolitics"]
    )
    posts_per_subreddit: int = Field(default=15, ge=1, le=50)
    user_agent: str = "NewsBot/0.1 (personal read-only aggregator)"


class RssFeedConfig(BaseModel):
    name: str
    url: str
    topic_hint: str = "general"
    tier: int = Field(default=2, ge=1, le=3)


class RssCollectorConfig(BaseModel):
    enabled: bool = True
    feeds: list[RssFeedConfig] = Field(default_factory=list)


class YouTubeChannelConfig(BaseModel):
    name: str
    channel_id: str
    topic_hint: str = "discovery"


class YouTubeCollectorConfig(BaseModel):
    enabled: bool = True
    max_videos_per_channel: int = Field(default=3, ge=1, le=15)
    channels: list[YouTubeChannelConfig] = Field(
        default_factory=lambda: [
            YouTubeChannelConfig(
                name="3Blue1Brown",
                channel_id="UCYO_jab_esuFRV4b17AJtAw",
                topic_hint="science_math",
            ),
            YouTubeChannelConfig(
                name="Veritasium",
                channel_id="UCHnyfMqiRRG1u-2MsSQLbXA",
                topic_hint="science_math",
            ),
        ]
    )


class HackerNewsCollectorConfig(BaseModel):
    enabled: bool = True
    min_score: int = Field(default=120, ge=10)
    max_stories: int = Field(default=20, ge=1, le=50)


class CollectorsConfig(BaseModel):
    x: XCollectorConfig = Field(default_factory=XCollectorConfig)
    instagram_dm: InstagramDmConfig = Field(default_factory=InstagramDmConfig)
    reddit: RedditCollectorConfig = Field(default_factory=RedditCollectorConfig)
    rss: RssCollectorConfig = Field(default_factory=RssCollectorConfig)
    youtube: YouTubeCollectorConfig = Field(default_factory=YouTubeCollectorConfig)
    hackernews: HackerNewsCollectorConfig = Field(default_factory=HackerNewsCollectorConfig)


class IMessageConfig(BaseModel):
    enabled: bool = True
    chat_db_path: str = "~/Library/Messages/chat.db"
    max_bubble_chars: int = Field(default=1500, ge=300, le=5000)
    bubble_delay_seconds: float = Field(default=0.6, ge=0.0, le=5.0)
    dry_run: bool = False

    @property
    def resolved_chat_db_path(self) -> Path:
        return Path(self.chat_db_path).expanduser()


class NewsBotConfig(BaseModel):
    user: UserConfig = Field(default_factory=UserConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    breaking: BreakingConfig = Field(default_factory=BreakingConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    topics: dict[str, float] = Field(
        default_factory=lambda: {
            "ai": 1.5,
            "global_politics": 1.2,
            "local_politics": 1.2,
            "science_math": 1.2,
            "discovery": 1.0,
        }
    )
    collectors: CollectorsConfig = Field(default_factory=CollectorsConfig)
    imessage: IMessageConfig = Field(default_factory=IMessageConfig)

    # Runtime-resolved paths (not persisted to YAML)
    db_path: Path = Field(default=Path("data/newsbot.db"), exclude=True)
    config_path: Path = Field(default=Path("config/local.yaml"), exclude=True)
    gemini_api_key: str | None = Field(default=None, exclude=True)


def load_config(
    config_path: str | Path | None = None,
    env_file: str | Path | None = ".env",
) -> NewsBotConfig:
    """Load configuration from .env and YAML (local.yaml -> example.yaml fallback)."""
    if env_file and Path(env_file).exists():
        load_dotenv(env_file, override=False)

    resolved_cfg_path = Path(
        config_path or os.getenv("NEWSBOT_CONFIG") or "config/local.yaml"
    )
    raw_data: dict = {}
    if resolved_cfg_path.exists():
        with resolved_cfg_path.open("r", encoding="utf-8") as fh:
            raw_data = yaml.safe_load(fh) or {}
    elif Path("config/example.yaml").exists():
        with Path("config/example.yaml").open("r", encoding="utf-8") as fh:
            raw_data = yaml.safe_load(fh) or {}

    cfg = NewsBotConfig.model_validate(raw_data)
    cfg.config_path = resolved_cfg_path
    cfg.db_path = Path(os.getenv("NEWSBOT_DB_PATH") or "data/newsbot.db")
    cfg.gemini_api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    return cfg


def save_config(cfg: NewsBotConfig, path: str | Path | None = None) -> Path:
    """Persist configuration to YAML without secrets."""
    target = Path(path or cfg.config_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = cfg.model_dump(mode="json")
    with target.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, sort_keys=False, allow_unicode=True)
    return target
