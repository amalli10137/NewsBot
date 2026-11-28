"""Two-way conversational agent for NewsBot (shared by iMessage and terminal chat)."""

from __future__ import annotations

import logging
from typing import Any

from newsbot.collectors.youtube import resolve_youtube_channel_id
from newsbot.config import NewsBotConfig, RssFeedConfig, YouTubeChannelConfig, save_config
from newsbot.db.store import NewsBotStore
from newsbot.pipeline.llm import GeminiClient
from newsbot.pipeline.synthesizer import BriefSynthesizer

logger = logging.getLogger("newsbot.imessage.agent")

LAST_INTERACTION_KV_KEY = "chat_last_interaction_id"

CHAT_SYSTEM_PROMPT = """You are NewsBot, the user's personal AI news, discovery, and DM-relay assistant communicating over iMessage.
Be concise, sharp, and conversational — write for a phone screen (short paragraphs, plain text, no giant markdown tables).

Capabilities via your tools:
- Look up full details, source tweets, insider commentary, and URLs for any numbered item `[#]` from the latest news or discovery brief.
- Look up full details for any breaking alert cluster `#ID`.
- Search the local archive of recently scraped posts from X, Reddit, RSS, YouTube, and Hacker News.
- Record preference feedback ("less crypto", "more philosophy", "more Georgia politics") and tune VIP X handles, YouTube channels, subreddits, or RSS feeds.
- Inspect recent relayed Instagram DMs and mute/unmute noisy IG senders or group threads.
- Check system/collector health status or trigger an on-demand news or discovery brief.

Always ground answers about scraped stories or DMs in tool results rather than guessing.
"""


class ChatAgent:
    """Interactive Gemini Pro agent with SQLite, preference, IG DM, YouTube, and brief tools."""

    def __init__(
        self,
        cfg: NewsBotConfig,
        store: NewsBotStore,
        llm: GeminiClient,
        synthesizer: BriefSynthesizer,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.llm = llm
        self.synthesizer = synthesizer

    def _tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": "get_brief_item_details",
                "description": "Get underlying posts, insider commentary, and URLs for a numbered item from the latest news or discovery brief (e.g., item 2).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item_number": {
                            "type": "integer",
                            "description": "1-based item number from the latest brief, e.g. 1, 2, 3.",
                        }
                    },
                    "required": ["item_number"],
                },
            },
            {
                "type": "function",
                "name": "get_cluster_details",
                "description": "Get full posts, insider quotes, and URLs for a StoryCluster by its cluster ID (e.g. from a breaking alert).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "cluster_id": {
                            "type": "integer",
                            "description": "Story cluster numeric ID.",
                        }
                    },
                    "required": ["cluster_id"],
                },
            },
            {
                "type": "function",
                "name": "search_news_archive",
                "description": "Full-text search across recently collected posts from X, Reddit, RSS, YouTube, and Hacker News.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Keywords or names to search for.",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum results to return (default 8).",
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "type": "function",
                "name": "record_preference_feedback",
                "description": "Save a user taste/curation preference (e.g., 'more frontier AI papers', 'more biohacking', 'less crypto drama').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "note": {
                            "type": "string",
                            "description": "Clear preference rule to guide future triage and briefs.",
                        },
                        "category": {
                            "type": "string",
                            "description": "Category such as 'boost', 'mute', 'topic', 'discovery', or 'schedule'.",
                        },
                    },
                    "required": ["note"],
                },
            },
            {
                "type": "function",
                "name": "update_vip_handle",
                "description": "Add, remove, or list VIP X insider handles (boosted weight and preserved quotes).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "remove", "list"],
                        },
                        "handle": {
                            "type": "string",
                            "description": "X handle without @ (required for add/remove).",
                        },
                    },
                    "required": ["action"],
                },
            },
            {
                "type": "function",
                "name": "manage_youtube_channels",
                "description": "Add, remove, or list YouTube channels tracked for educational/curiosity video releases (accepts @handle, URL, or UC... channel_id).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "remove", "list"],
                        },
                        "channel": {
                            "type": "string",
                            "description": "YouTube @handle, channel URL, name, or UC... channel_id.",
                        },
                        "topic_hint": {
                            "type": "string",
                            "description": "Optional topic hint such as 'science_math', 'ai', or 'discovery'.",
                        },
                    },
                    "required": ["action"],
                },
            },
            {
                "type": "function",
                "name": "manage_subreddits",
                "description": "Add, remove, or list tracked Reddit subreddits.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "remove", "list"],
                        },
                        "subreddit": {
                            "type": "string",
                            "description": "Subreddit name without r/ (required for add/remove).",
                        },
                    },
                    "required": ["action"],
                },
            },
            {
                "type": "function",
                "name": "manage_rss_feeds",
                "description": "Add, remove, or list RSS/Substack/local-news feeds.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "remove", "list"],
                        },
                        "name": {
                            "type": "string",
                            "description": "Feed display name.",
                        },
                        "url": {
                            "type": "string",
                            "description": "RSS/Atom feed URL (required for add).",
                        },
                        "topic_hint": {
                            "type": "string",
                            "description": "Topic hint: ai, global_politics, local_politics, science_math, or discovery.",
                        },
                    },
                    "required": ["action"],
                },
            },
            {
                "type": "function",
                "name": "list_recent_ig_dms",
                "description": "List recent Instagram DMs captured by the read-only relay.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "Number of recent DMs to return (default 10).",
                        }
                    },
                },
            },
            {
                "type": "function",
                "name": "mute_ig_thread",
                "description": "Mute or unmute an Instagram DM sender or thread so it stops (or resumes) relaying to iMessage.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "Instagram username, thread title, or thread ID.",
                        },
                        "muted": {
                            "type": "boolean",
                            "description": "True to mute, False to unmute (default true).",
                        },
                    },
                    "required": ["target"],
                },
            },
            {
                "type": "function",
                "name": "get_system_status",
                "description": "Return collector health, item counts, schedule, and quiet-hours configuration.",
                "parameters": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "type": "function",
                "name": "generate_brief_now",
                "description": "Generate an on-demand news brief right now from recent clusters.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "include_already_briefed": {
                            "type": "boolean",
                            "description": "Include stories already covered in an earlier brief today (default false).",
                        }
                    },
                },
            },
            {
                "type": "function",
                "name": "generate_discovery_brief_now",
                "description": "Generate an on-demand 'You May Find This Interesting' curiosity & YouTube brief right now.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "include_already_briefed": {
                            "type": "boolean",
                            "description": "Include discovery items already covered recently (default false).",
                        }
                    },
                },
            },
        ]

    def _tool_handlers(self) -> dict[str, Any]:
        return {
            "get_brief_item_details": self._tool_get_brief_item_details,
            "get_cluster_details": self._tool_get_cluster_details,
            "search_news_archive": self._tool_search_news_archive,
            "record_preference_feedback": self._tool_record_feedback,
            "update_vip_handle": self._tool_update_vip_handle,
            "manage_youtube_channels": self._tool_manage_youtube_channels,
            "manage_subreddits": self._tool_manage_subreddits,
            "manage_rss_feeds": self._tool_manage_rss_feeds,
            "list_recent_ig_dms": self._tool_list_recent_ig_dms,
            "mute_ig_thread": self._tool_mute_ig_thread,
            "get_system_status": self._tool_get_system_status,
            "generate_brief_now": self._tool_generate_brief_now,
            "generate_discovery_brief_now": self._tool_generate_discovery_brief_now,
        }

    def _tool_get_brief_item_details(self, args: dict[str, Any]) -> dict[str, Any]:
        num = int(args["item_number"])
        item = self.store.get_latest_brief_item(num)
        if not item:
            return {"error": f"No item [{num}] found in the latest brief."}
        out: dict[str, Any] = item.model_dump()
        if item.cluster_id is not None:
            out["sources"] = self._hydrate_cluster_sources(item.cluster_id)
        return out

    def _tool_get_cluster_details(self, args: dict[str, Any]) -> dict[str, Any]:
        cid = int(args["cluster_id"])
        sources = self._hydrate_cluster_sources(cid)
        if not sources:
            return {"error": f"No items found for cluster #{cid}."}
        return {"cluster_id": cid, "sources": sources}

    def _hydrate_cluster_sources(self, cluster_id: int) -> list[dict[str, Any]]:
        rows = self.store.get_cluster_items(cluster_id)[:8]
        return [
            {
                "source": raw.source,
                "author": f"@{raw.author_handle}" if raw.author_handle else raw.author_name,
                "is_vip": raw.is_vip,
                "published_at": raw.published_at,
                "url": raw.canonical_url,
                "text": raw.text[:600],
                "quoted_text": raw.quoted_text[:300],
                "summary": analysis.one_line_summary,
                "why_it_matters": analysis.why_it_matters,
                "insider_quote": analysis.insider_quote,
            }
            for raw, analysis in rows
        ]

    def _tool_search_news_archive(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        limit = min(int(args.get("limit", 8)), 15)
        results = self.store.search_items_fts(query, limit=limit)
        return {"query": query, "count": len(results), "results": results}

    def _tool_record_feedback(self, args: dict[str, Any]) -> dict[str, Any]:
        note = str(args.get("note", "")).strip()
        category = str(args.get("category", "general")).strip() or "general"
        if not note:
            return {"error": "Empty feedback note."}
        self.store.add_feedback(note, category=category)
        return {"saved": True, "note": note, "category": category}

    def _tool_update_vip_handle(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "list")).lower()
        handle = str(args.get("handle", "")).strip().lstrip("@").lower()
        vips = list(self.cfg.collectors.x.vip_handles)

        if action == "list":
            return {"vip_handles": vips}
        if not handle:
            return {"error": "Handle is required for add/remove."}

        if action == "add" and handle not in vips:
            vips.append(handle)
        elif action == "remove" and handle in vips:
            vips.remove(handle)

        self.cfg.collectors.x.vip_handles = vips
        save_config(self.cfg)
        return {"vip_handles": vips, "updated": True}

    async def _tool_manage_youtube_channels(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "list")).lower()
        channels = list(self.cfg.collectors.youtube.channels)

        if action == "list":
            return {"channels": [c.model_dump() for c in channels]}

        raw_target = str(args.get("channel", "")).strip()
        if not raw_target:
            return {"error": "Channel handle, name, URL, or UC... ID is required."}

        if action == "remove":
            needle = raw_target.lstrip("@").lower()
            remaining = [
                c
                for c in channels
                if c.name.lower() != needle and c.channel_id.lower() != needle
            ]
            removed = len(channels) - len(remaining)
            self.cfg.collectors.youtube.channels = remaining
            if removed:
                save_config(self.cfg)
            return {"removed": removed, "channels": [c.model_dump() for c in remaining]}

        if action == "add":
            resolved = await resolve_youtube_channel_id(raw_target)
            if not resolved:
                return {
                    "error": f"Could not resolve '{raw_target}' to a YouTube channel ID. Try passing the full channel URL or UC... channel ID."
                }
            name, channel_id = resolved
            if any(c.channel_id == channel_id for c in channels):
                return {"already_tracked": True, "name": name, "channel_id": channel_id}
            topic_hint = str(args.get("topic_hint") or "discovery")
            channels.append(
                YouTubeChannelConfig(name=name, channel_id=channel_id, topic_hint=topic_hint)
            )
            self.cfg.collectors.youtube.channels = channels
            save_config(self.cfg)
            return {"added": True, "name": name, "channel_id": channel_id}

        return {"error": f"Unsupported action: {action}"}

    def _tool_manage_subreddits(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "list")).lower()
        subs = list(self.cfg.collectors.reddit.subreddits)
        if action == "list":
            return {"subreddits": subs}

        sub = str(args.get("subreddit", "")).strip().removeprefix("r/").strip("/")
        if not sub:
            return {"error": "Subreddit name is required."}

        if action == "add" and all(s.lower() != sub.lower() for s in subs):
            subs.append(sub)
        elif action == "remove":
            subs = [s for s in subs if s.lower() != sub.lower()]

        self.cfg.collectors.reddit.subreddits = subs
        save_config(self.cfg)
        return {"subreddits": subs, "updated": True}

    def _tool_manage_rss_feeds(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "list")).lower()
        feeds = list(self.cfg.collectors.rss.feeds)
        if action == "list":
            return {"feeds": [f.model_dump() for f in feeds]}

        name = str(args.get("name", "")).strip()
        url = str(args.get("url", "")).strip()

        if action == "add":
            if not url:
                return {"error": "Feed URL is required to add an RSS feed."}
            if any(f.url.lower() == url.lower() for f in feeds):
                return {"already_tracked": True, "url": url}
            feeds.append(
                RssFeedConfig(
                    name=name or url,
                    url=url,
                    topic_hint=str(args.get("topic_hint") or "discovery"),
                )
            )
            self.cfg.collectors.rss.feeds = feeds
            save_config(self.cfg)
            return {"added": True, "feeds_count": len(feeds)}

        if action == "remove":
            needle = (name or url).lower()
            remaining = [
                f for f in feeds if f.name.lower() != needle and f.url.lower() != needle
            ]
            self.cfg.collectors.rss.feeds = remaining
            save_config(self.cfg)
            return {"removed": len(feeds) - len(remaining), "feeds_count": len(remaining)}

        return {"error": f"Unsupported action: {action}"}

    def _tool_list_recent_ig_dms(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = min(int(args.get("limit", 10)), 25)
        msgs = self.store.get_recent_ig_messages(limit=limit)
        return {"count": len(msgs), "messages": msgs}

    def _tool_mute_ig_thread(self, args: dict[str, Any]) -> dict[str, Any]:
        target = str(args.get("target", "")).strip().lstrip("@").lower()
        muted = bool(args.get("muted", True))
        if not target:
            return {"error": "Target username or thread name is required."}

        db_updated = self.store.set_ig_mute(target, muted=muted)
        muted_list = list(self.cfg.collectors.instagram_dm.muted_senders)
        if muted and target not in muted_list:
            muted_list.append(target)
        elif not muted and target in muted_list:
            muted_list.remove(target)
        self.cfg.collectors.instagram_dm.muted_senders = muted_list
        save_config(self.cfg)
        return {
            "target": target,
            "muted": muted,
            "db_threads_updated": db_updated,
            "muted_senders": muted_list,
        }

    def _tool_get_system_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {
            "stats": self.store.get_stats(),
            "collectors": [h.model_dump() for h in self.store.get_all_collector_health()],
            "schedule": self.cfg.schedule.model_dump(),
            "local_region": self.cfg.user.local_region,
            "ig_dm_enabled": self.cfg.collectors.instagram_dm.enabled,
            "youtube_channels": len(self.cfg.collectors.youtube.channels),
        }

    async def _tool_generate_brief_now(self, args: dict[str, Any]) -> dict[str, Any]:
        include_briefed = bool(args.get("include_already_briefed", False))
        res = await self.synthesizer.generate_brief(
            brief_type="on_demand",
            since_hours=24,
            include_already_briefed=include_briefed,
        )
        if not res:
            return {"brief": None, "message": "No new unbriefed stories available right now."}
        brief_id, content = res
        return {"brief_id": brief_id, "brief": content}

    async def _tool_generate_discovery_brief_now(self, args: dict[str, Any]) -> dict[str, Any]:
        include_briefed = bool(args.get("include_already_briefed", False))
        res = await self.synthesizer.generate_discovery_brief(
            since_hours=48,
            include_already_briefed=include_briefed,
        )
        if not res:
            return {"brief": None, "message": "No new discovery items or YouTube drops available right now."}
        brief_id, content = res
        return {"brief_id": brief_id, "brief": content}

    async def reply(self, user_text: str, sender_handle: str = "terminal") -> str:
        """Process an incoming user message and return the assistant reply."""
        self.store.log_imessage("in", sender_handle, user_text)
        prev_id = self.store.get_kv(LAST_INTERACTION_KV_KEY)

        latest_brief = self.store.get_latest_brief()
        brief_context = ""
        if latest_brief:
            brief_context = (
                f"\n\nLatest brief (#{latest_brief.id}, {latest_brief.brief_type}, "
                f"{latest_brief.created_at}):\n{latest_brief.content_text[:2000]}"
            )

        system_instruction = CHAT_SYSTEM_PROMPT + brief_context

        try:
            reply_text, new_id = await self.llm.chat_with_tools(
                model=self.cfg.models.chat_model,
                user_message=user_text,
                system_instruction=system_instruction,
                tools=self._tool_definitions(),
                tool_handlers=self._tool_handlers(),
                previous_interaction_id=prev_id,
            )
        except Exception as exc:
            if prev_id:
                logger.warning("Chat failed with previous_interaction_id (%s); retrying fresh", exc)
                reply_text, new_id = await self.llm.chat_with_tools(
                    model=self.cfg.models.chat_model,
                    user_message=user_text,
                    system_instruction=system_instruction,
                    tools=self._tool_definitions(),
                    tool_handlers=self._tool_handlers(),
                    previous_interaction_id=None,
                )
            else:
                raise

        if new_id:
            self.store.set_kv(LAST_INTERACTION_KV_KEY, new_id)

        return reply_text or "Got it — let me know if you want me to dig into anything."
