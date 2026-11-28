"""Tests for Phase 2 (Instagram DM relay) and Phase 3 (YouTube, HN, Discovery, Chat tools)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from newsbot.collectors.hackernews import parse_hn_story
from newsbot.collectors.ig_dm import format_ig_dm_relay, parse_ig_inbox_payload
from newsbot.collectors.youtube import parse_youtube_feed_xml
from newsbot.config import NewsBotConfig, YouTubeChannelConfig
from newsbot.db.models import ItemAnalysis, RawItem
from newsbot.db.store import NewsBotStore
from newsbot.imessage.agent import ChatAgent


class _DummyLLM:
    """Stub LLM client for testing ChatAgent tool handlers offline."""


class _DummySynthesizer:
    """Stub synthesizer for testing ChatAgent tool handlers offline."""


def _sample_ig_payload() -> dict[str, Any]:
    return {
        "viewer": {"pk": "100", "username": "me"},
        "inbox": {
            "threads": [
                {
                    "thread_id": "t_alex",
                    "thread_title": "Alex Rivera",
                    "is_group": False,
                    "users": [{"pk": "200", "username": "alexr", "full_name": "Alex Rivera"}],
                    "items": [
                        {
                            "item_id": "m2",
                            "user_id": "200",
                            "item_type": "reel_share",
                            "reel_share": {"text": "Check out this wild math visual"},
                            "timestamp": 1764345600000000,
                        },
                        {
                            "item_id": "m1",
                            "user_id": "200",
                            "item_type": "text",
                            "text": "Are we still on for coffee tomorrow?",
                            "timestamp": 1764345500000000,
                        },
                        {
                            "item_id": "m0",
                            "user_id": "100",  # own sent message -> must be skipped
                            "item_type": "text",
                            "text": "Hey!",
                            "timestamp": 1764345400000000,
                        },
                    ],
                },
                {
                    "thread_id": "t_group",
                    "thread_title": "Meme Squad",
                    "is_group": True,
                    "users": [{"pk": "300", "username": "sam", "full_name": "Sam"}],
                    "items": [
                        {
                            "item_id": "g1",
                            "user_id": "300",
                            "item_type": "voice_media",
                            "timestamp": 1764345700000000,
                        }
                    ],
                },
            ]
        },
    }


def test_ig_inbox_parsing_filtering_and_relay_formatting(tmp_path: Path) -> None:
    payload = _sample_ig_payload()

    # Default skips group chats and skips viewer's own message
    msgs = parse_ig_inbox_payload(payload, relay_group_chats=False)
    assert len(msgs) == 2
    assert [m.item_id for m in msgs] == ["m1", "m2"]  # oldest -> newest
    assert msgs[0].sender_username == "alexr"
    assert "[Shared a reel]" in msgs[1].text

    bubbles = format_ig_dm_relay(msgs)
    assert len(bubbles) == 1
    assert "Instagram DM from Alex Rivera (@alexr)" in bubbles[0]
    assert "coffee tomorrow" in bubbles[0]

    # Including group chats picks up voice note
    with_groups = parse_ig_inbox_payload(payload, relay_group_chats=True)
    assert len(with_groups) == 3
    assert any(m.item_type == "voice_media" and m.is_group for m in with_groups)

    # SQLite dedup and mute state
    store = NewsBotStore(tmp_path / "ig.db")
    try:
        first_new = store.record_ig_messages(msgs)
        assert len(first_new) == 2
        second_new = store.record_ig_messages(msgs)
        assert second_new == []

        assert store.is_ig_thread_muted("t_alex", "alexr") is False
        assert store.set_ig_mute("alexr", muted=True) == 1
        assert store.is_ig_thread_muted("t_alex", "alexr") is True
    finally:
        store.close()


def test_youtube_rss_and_hackernews_parsing() -> None:
    sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
          xmlns:media="http://search.yahoo.com/mrss/"
          xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>yt:video:abc123XYZ</id>
        <yt:videoId>abc123XYZ</yt:videoId>
        <title>Visualizing Transformers Geometrically</title>
        <link rel="alternate" href="https://www.youtube.com/watch?v=abc123XYZ"/>
        <published>2026-11-28T10:00:00+00:00</published>
        <media:group>
          <media:description>A geometric intuition for attention heads.</media:description>
        </media:group>
      </entry>
    </feed>
    """
    chan = YouTubeChannelConfig(
        name="3Blue1Brown",
        channel_id="UCYO_jab_esuFRV4b17AJtAw",
        topic_hint="science_math",
    )
    yt_items = parse_youtube_feed_xml(sample_xml, channel=chan, max_videos=3)
    assert len(yt_items) == 1
    assert yt_items[0].source == "youtube"
    assert yt_items[0].is_vip is True
    assert yt_items[0].canonical_url == "https://www.youtube.com/watch?v=abc123XYZ"
    assert "3Blue1Brown" in yt_items[0].text

    hn_low = parse_hn_story({"id": 1, "type": "story", "title": "Small post", "score": 25}, min_score=120)
    assert hn_low is None

    hn_ok = parse_hn_story(
        {
            "id": 4242,
            "type": "story",
            "title": "New proof simplifies prime gap bounds",
            "url": "https://example.org/primes",
            "by": "euler",
            "score": 380,
            "descendants": 95,
            "time": 1764345600,
        },
        min_score=120,
    )
    assert hn_ok is not None
    assert hn_ok.source == "hackernews"
    assert hn_ok.engagement["score"] == 380


def test_discovery_cluster_selection_prioritizes_youtube_and_novelty(tmp_path: Path) -> None:
    store = NewsBotStore(tmp_path / "disc.db")
    try:
        store.upsert_raw_items(
            [
                RawItem(
                    source="youtube",
                    external_id="vid1",
                    canonical_url="https://www.youtube.com/watch?v=vid1",
                    author_handle="3blue1brown",
                    text="[YouTube — 3Blue1Brown] New Topology Essence",
                    is_vip=True,
                ),
                RawItem(
                    source="hackernews",
                    external_id="hn1",
                    canonical_url="https://example.com/biohacking-circadian",
                    author_handle="hn_user",
                    text="Deep dive into circadian biology and light exposure",
                ),
                RawItem(
                    source="rss",
                    external_id="routine1",
                    canonical_url="https://example.com/routine-earnings",
                    author_handle="wire",
                    text="Routine quarterly filing",
                ),
            ]
        )
        pending = store.get_untriaged_items()
        store.save_analysis_and_cluster(
            pending[0],
            ItemAnalysis(
                item_id=pending[0].id,  # type: ignore[arg-type]
                topic="science_math",
                importance_score=7.5,
                breaking_score=2.0,
                novelty_score=9.2,
                one_line_summary="New 3Blue1Brown visual math release on topology.",
                event_label="3Blue1Brown topology video",
                embedding=[1.0, 0.0, 0.0],
            ),
        )
        store.save_analysis_and_cluster(
            pending[1],
            ItemAnalysis(
                item_id=pending[1].id,  # type: ignore[arg-type]
                topic="discovery",
                importance_score=6.8,
                breaking_score=1.0,
                novelty_score=8.5,
                one_line_summary="Evidence-based circadian light timing essay.",
                event_label="Circadian biohacking essay",
                embedding=[0.0, 1.0, 0.0],
            ),
        )
        store.save_analysis_and_cluster(
            pending[2],
            ItemAnalysis(
                item_id=pending[2].id,  # type: ignore[arg-type]
                topic="global_politics",
                importance_score=4.0,
                breaking_score=1.0,
                novelty_score=3.0,
                one_line_summary="Routine quarterly filing.",
                event_label="Routine filing",
                embedding=[0.0, 0.0, 1.0],
            ),
        )

        picks = store.get_discovery_clusters(min_novelty=6.5)
        assert len(picks) == 2
        assert picks[0].headline == "3Blue1Brown topology video"
        assert picks[1].headline == "Circadian biohacking essay"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_chat_agent_management_tools(tmp_path: Path) -> None:
    cfg = NewsBotConfig()
    cfg.config_path = tmp_path / "local.yaml"
    store = NewsBotStore(tmp_path / "agent.db")
    try:
        agent = ChatAgent(
            cfg=cfg,
            store=store,
            llm=_DummyLLM(),  # type: ignore[arg-type]
            synthesizer=_DummySynthesizer(),  # type: ignore[arg-type]
        )

        # Subreddit add/remove
        res_sub = agent._tool_manage_subreddits({"action": "add", "subreddit": "r/Biohackers"})
        assert "Biohackers" in res_sub["subreddits"]
        res_sub_rm = agent._tool_manage_subreddits({"action": "remove", "subreddit": "Biohackers"})
        assert "Biohackers" not in res_sub_rm["subreddits"]

        # YouTube add by direct UC... ID (no network needed) & remove
        res_yt = await agent._tool_manage_youtube_channels(
            {"action": "add", "channel": "UCabcdefghijklmnopqrstuv", "topic_hint": "discovery"}
        )
        assert res_yt["added"] is True
        res_yt_rm = await agent._tool_manage_youtube_channels(
            {"action": "remove", "channel": "UCabcdefghijklmnopqrstuv"}
        )
        assert res_yt_rm["removed"] == 1

        # RSS feed add & remove
        res_rss = agent._tool_manage_rss_feeds(
            {"action": "add", "name": "Test Blog", "url": "https://example.com/rss", "topic_hint": "discovery"}
        )
        assert res_rss["added"] is True

        # IG mute persists to config
        res_mute = agent._tool_mute_ig_thread({"target": "@noisy_friend", "muted": True})
        assert "noisy_friend" in res_mute["muted_senders"]

        # Natural-language settings update (schedule, local region, breaking toggle)
        res_cfg = agent._tool_update_bot_settings(
            {
                "morning_brief": "8:15",
                "quiet_hours_start": "22:30",
                "local_region": "Atlanta, GA",
                "breaking_enabled": False,
            }
        )
        assert res_cfg["updated"] is True
        assert cfg.schedule.morning_brief == "08:15"
        assert cfg.schedule.quiet_hours_start == "22:30"
        assert cfg.user.local_region == "Atlanta, GA"
        assert cfg.breaking.enabled is False
        assert cfg.config_path.exists()
    finally:
        store.close()
