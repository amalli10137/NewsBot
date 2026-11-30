"""Natural-language two-way conversational agent for NewsBot (iMessage & terminal chat)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from newsbot.collectors.youtube import resolve_youtube_channel_id
from newsbot.config import NewsBotConfig, RssFeedConfig, YouTubeChannelConfig, save_config
from newsbot.db.store import NewsBotStore
from newsbot.pipeline.llm import GeminiClient
from newsbot.pipeline.synthesizer import BriefSynthesizer

logger = logging.getLogger("newsbot.imessage.agent")

LAST_INTERACTION_KV_KEY = "chat_last_interaction_id"

CHAT_SYSTEM_PROMPT = """You are NewsBot, the user's personal AI chief-of-staff for news, discovery, and Instagram DMs, texting with them over iMessage.

How to communicate:
- Talk naturally like a sharp, helpful human assistant texting on iMessage — short paragraphs, plain text, zero robotic command menus or syntax instructions.
- The user should NEVER have to memorize commands. Interpret casual, natural sentences directly and proactively call the right tools to get things done.
  - e.g. "Wait what did people say about that AI paper this morning?" -> check recent briefs / search archive and answer with insider quotes & links.
  - e.g. "Push my morning brief to 8:15 and start covering Atlanta local politics" -> call `update_bot_settings`.
  - e.g. "Let me know whenever 3Blue1Brown or Veritasium posts" -> call `manage_youtube_channels`.
  - e.g. "Did anyone DM me on insta?" -> call `check_instagram_dms_now` or `list_recent_ig_dms`.
  - e.g. "Go check X right now, did something just drop?" -> call `refresh_feeds_now` then search/summarize.
  - e.g. "Stop forwarding messages from that meme group" -> call `mute_ig_thread`.
  - e.g. "Find some new AI researchers or biohacking people on X I'd like" -> call `discover_new_x_accounts`.
  - e.g. "Who have you been reading on X for me?" -> call `list_watched_x_accounts`.
  - e.g. "Start reading @karpathy" or "Drop @someone" -> call `manage_watched_x_accounts`.
- You can also answer general follow-up questions about science, math, politics, or AI naturally in conversation.
- Always ground claims about scraped stories, links, and Instagram DMs in tool results rather than guessing.
"""

AsyncAction = Callable[[], Awaitable[dict[str, Any]]]
AsyncDiscoverAction = Callable[..., Awaitable[dict[str, Any]]]


class ChatAgent:
    """Conversational Gemini Pro agent with full natural-language control over NewsBot."""

    def __init__(
        self,
        cfg: NewsBotConfig,
        store: NewsBotStore,
        llm: GeminiClient,
        synthesizer: BriefSynthesizer,
        *,
        on_collect_now: AsyncAction | None = None,
        on_check_ig_now: AsyncAction | None = None,
        on_discover_accounts: AsyncDiscoverAction | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.llm = llm
        self.synthesizer = synthesizer
        self._on_collect_now = on_collect_now
        self._on_check_ig_now = on_check_ig_now
        self._on_discover_accounts = on_discover_accounts

    def _tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": "get_brief_item_details",
                "description": "Get full posts, insider commentary, and URLs for an item from a recent brief by item number (and optional brief_id; defaults to latest brief).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item_number": {
                            "type": "integer",
                            "description": "1-based item number from the brief, e.g. 1, 2, 3.",
                        },
                        "brief_id": {
                            "type": "integer",
                            "description": "Optional specific brief ID (if referencing an earlier brief rather than the latest).",
                        },
                    },
                    "required": ["item_number"],
                },
            },
            {
                "type": "function",
                "name": "get_recent_briefs",
                "description": "List the last few sent briefs (morning, evening, discovery) and their numbered items so you can find a story the user refers to casually.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "How many recent briefs to fetch (default 3, max 6).",
                        }
                    },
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
                            "description": "Keywords, people, labs, or topics to search for.",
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
                "name": "update_bot_settings",
                "description": "Update NewsBot's live schedule, quiet hours, local region, interest/discovery guidance, or breaking-alert toggle from natural user requests.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "morning_brief": {
                            "type": "string",
                            "description": "24h HH:MM time for morning brief (e.g. '08:15').",
                        },
                        "evening_brief": {
                            "type": "string",
                            "description": "24h HH:MM time for evening brief (e.g. '19:00').",
                        },
                        "discovery_brief": {
                            "type": "string",
                            "description": "24h HH:MM time for daily discovery brief (e.g. '12:30').",
                        },
                        "quiet_hours_start": {
                            "type": "string",
                            "description": "24h HH:MM start of quiet hours (e.g. '22:30').",
                        },
                        "quiet_hours_end": {
                            "type": "string",
                            "description": "24h HH:MM end of quiet hours (e.g. '07:00').",
                        },
                        "local_region": {
                            "type": "string",
                            "description": "City/state/region for local politics coverage.",
                        },
                        "interest_notes": {
                            "type": "string",
                            "description": "Updated news curation interest notes.",
                        },
                        "discovery_notes": {
                            "type": "string",
                            "description": "Updated curiosity/discovery interest notes.",
                        },
                        "breaking_enabled": {
                            "type": "boolean",
                            "description": "Enable or pause immediate breaking-news interrupts.",
                        },
                        "discovery_enabled": {
                            "type": "boolean",
                            "description": "Enable or pause the daily discovery brief.",
                        },
                    },
                },
            },
            {
                "type": "function",
                "name": "record_preference_feedback",
                "description": "Save an ongoing taste/curation note (e.g., 'more frontier AI papers', 'more biohacking', 'less crypto drama') that guides future triage and briefs.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "note": {
                            "type": "string",
                            "description": "Clear preference rule to guide future triage and briefs.",
                        },
                        "category": {
                            "type": "string",
                            "description": "Category such as 'boost', 'mute', 'topic', or 'discovery'.",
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
                "name": "list_watched_x_accounts",
                "description": "List X accounts NewsBot is passively reading (both auto-discovered voices and user-added accounts), including why each was picked and their signal score.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "include_muted_or_pruned": {
                            "type": "boolean",
                            "description": "Include muted/pruned accounts as well (default false).",
                        }
                    },
                },
            },
            {
                "type": "function",
                "name": "manage_watched_x_accounts",
                "description": "Add, mute, or remove an X account from NewsBot's read-only watched profile rotation (safe alternative to clicking Follow on X).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "mute", "remove"],
                        },
                        "handle": {
                            "type": "string",
                            "description": "X handle (with or without @).",
                        },
                        "topic": {
                            "type": "string",
                            "description": "Optional topic such as ai, global_politics, local_politics, science_math, or discovery.",
                        },
                        "reason": {
                            "type": "string",
                            "description": "Optional short note on why to watch this account.",
                        },
                    },
                    "required": ["action", "handle"],
                },
            },
            {
                "type": "function",
                "name": "discover_new_x_accounts",
                "description": "Actively search for new high-signal people on X the user would enjoy reading (from organic retweet/quote citations + domain expertise) and add them to read-only rotation.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "topic_focus": {
                            "type": "string",
                            "description": "Optional specific topic or angle (e.g. 'frontier AI researchers', 'biohacking', 'Atlanta local politics').",
                        },
                        "max_new": {
                            "type": "integer",
                            "description": "Maximum number of new accounts to add (default 4, max 8).",
                        },
                    },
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
                "description": "List recent Instagram DMs already captured by the read-only relay.",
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
                "name": "check_instagram_dms_now",
                "description": "Immediately check the Instagram Direct inbox right now (read-only, no Seen receipts) and return any new DMs.",
                "parameters": {
                    "type": "object",
                    "properties": {},
                },
            },
            {
                "type": "function",
                "name": "mute_ig_thread",
                "description": "Mute or unmute an Instagram DM sender or group thread so it stops (or resumes) relaying to iMessage.",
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
                "name": "refresh_feeds_now",
                "description": "Trigger an immediate live scrape and triage cycle across X, Reddit, RSS, YouTube, and Hacker News right now.",
                "parameters": {
                    "type": "object",
                    "properties": {},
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
            "get_recent_briefs": self._tool_get_recent_briefs,
            "get_cluster_details": self._tool_get_cluster_details,
            "search_news_archive": self._tool_search_news_archive,
            "update_bot_settings": self._tool_update_bot_settings,
            "record_preference_feedback": self._tool_record_feedback,
            "update_vip_handle": self._tool_update_vip_handle,
            "list_watched_x_accounts": self._tool_list_watched_x_accounts,
            "manage_watched_x_accounts": self._tool_manage_watched_x_accounts,
            "discover_new_x_accounts": self._tool_discover_new_x_accounts,
            "manage_youtube_channels": self._tool_manage_youtube_channels,
            "manage_subreddits": self._tool_manage_subreddits,
            "manage_rss_feeds": self._tool_manage_rss_feeds,
            "list_recent_ig_dms": self._tool_list_recent_ig_dms,
            "check_instagram_dms_now": self._tool_check_ig_dms_now,
            "mute_ig_thread": self._tool_mute_ig_thread,
            "refresh_feeds_now": self._tool_refresh_feeds_now,
            "get_system_status": self._tool_get_system_status,
            "generate_brief_now": self._tool_generate_brief_now,
            "generate_discovery_brief_now": self._tool_generate_discovery_brief_now,
        }

    def _tool_get_brief_item_details(self, args: dict[str, Any]) -> dict[str, Any]:
        num = int(args["item_number"])
        brief_id = args.get("brief_id")
        target_brief = None
        if brief_id is not None:
            for b in self.store.get_recent_briefs(limit=6):
                if b.id == int(brief_id):
                    target_brief = b
                    break
        else:
            target_brief = self.store.get_latest_brief()

        if not target_brief:
            return {"error": "No matching brief found."}
        item = next((it for it in target_brief.items if it.item_number == num), None)
        if not item:
            return {"error": f"No item [{num}] found in brief #{target_brief.id}."}
        out: dict[str, Any] = item.model_dump()
        out["brief_id"] = target_brief.id
        out["brief_type"] = target_brief.brief_type
        if item.cluster_id is not None:
            out["sources"] = self._hydrate_cluster_sources(item.cluster_id)
        return out

    def _tool_get_recent_briefs(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = min(int(args.get("limit", 3)), 6)
        briefs = self.store.get_recent_briefs(limit=limit)
        return {
            "briefs": [
                {
                    "brief_id": b.id,
                    "brief_type": b.brief_type,
                    "created_at": b.created_at,
                    "items": [
                        {
                            "item_number": it.item_number,
                            "cluster_id": it.cluster_id,
                            "topic": it.topic,
                            "headline": it.headline,
                            "urls": it.urls[:2],
                        }
                        for it in b.items
                    ],
                }
                for b in briefs
            ]
        }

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

    def _tool_update_bot_settings(self, args: dict[str, Any]) -> dict[str, Any]:
        changed: dict[str, Any] = {}
        schedule_fields = (
            "morning_brief",
            "evening_brief",
            "discovery_brief",
            "quiet_hours_start",
            "quiet_hours_end",
        )
        for field in schedule_fields:
            if args.get(field):
                val = str(args[field]).strip()
                # Validate HH:MM format
                parts = val.split(":")
                if len(parts) != 2 or not (0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59):
                    return {"error": f"Invalid HH:MM time for {field}: {val}"}
                norm = f"{int(parts[0]):02d}:{int(parts[1]):02d}"
                setattr(self.cfg.schedule, field, norm)
                changed[field] = norm

        for field in ("local_region", "interest_notes", "discovery_notes"):
            if args.get(field) is not None and str(args[field]).strip():
                val = str(args[field]).strip()
                setattr(self.cfg.user, field, val)
                changed[field] = val

        if "breaking_enabled" in args and args["breaking_enabled"] is not None:
            self.cfg.breaking.enabled = bool(args["breaking_enabled"])
            changed["breaking_enabled"] = self.cfg.breaking.enabled

        if "discovery_enabled" in args and args["discovery_enabled"] is not None:
            self.cfg.discovery.enabled = bool(args["discovery_enabled"])
            changed["discovery_enabled"] = self.cfg.discovery.enabled

        if changed:
            save_config(self.cfg)
        return {"updated": bool(changed), "changes": changed}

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

    def _tool_list_watched_x_accounts(self, args: dict[str, Any]) -> dict[str, Any]:
        include_all = bool(args.get("include_muted_or_pruned", False))
        accounts = self.store.list_watched_accounts(status=None if include_all else "watching")
        return {
            "count": len(accounts),
            "accounts": [
                {
                    "handle": f"@{a.handle}",
                    "origin": a.origin,
                    "status": a.status,
                    "topic": a.topic,
                    "reason": a.reason,
                    "posts_seen": a.posts_seen,
                    "avg_importance": round(a.avg_importance, 2),
                }
                for a in accounts
            ],
        }

    def _tool_manage_watched_x_accounts(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action", "")).lower()
        handle = str(args.get("handle", "")).strip().lstrip("@").lower()
        if not handle:
            return {"error": "X handle is required."}

        if action == "add":
            saved = self.store.upsert_watched_account(
                handle,
                origin="user_added",
                status="watching",
                reason=str(args.get("reason") or "Requested by user").strip(),
                topic=str(args.get("topic") or "general").strip(),
            )
            return {"added": True, "account": saved.model_dump()}

        if action == "mute":
            saved = self.store.upsert_watched_account(handle, origin="user_added", status="muted")
            return {"muted": True, "handle": f"@{saved.handle}"}

        if action == "remove":
            deleted = self.store.delete_watched_account(handle)
            return {"removed": deleted, "handle": f"@{handle}"}

        return {"error": f"Unsupported action: {action}"}

    async def _tool_discover_new_x_accounts(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self._on_discover_accounts:
            return {"error": "Account discovery engine is only available inside the live daemon."}
        topic_focus = str(args.get("topic_focus") or "").strip()
        max_new = min(max(int(args.get("max_new", 4)), 1), 8)
        return await self._on_discover_accounts(topic_focus=topic_focus, max_new=max_new)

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
                    "error": f"Could not resolve '{raw_target}' to a YouTube channel ID. Try passing the channel URL or handle."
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

    async def _tool_check_ig_dms_now(self, _args: dict[str, Any]) -> dict[str, Any]:
        if not self._on_check_ig_now:
            return {
                "note": "Live IG check is only available when running inside the daemon; showing cached DMs.",
                "recent_messages": self.store.get_recent_ig_messages(limit=8),
            }
        summary = await self._on_check_ig_now()
        return {
            "summary": summary,
            "recent_messages": self.store.get_recent_ig_messages(limit=8),
        }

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

    async def _tool_refresh_feeds_now(self, _args: dict[str, Any]) -> dict[str, Any]:
        if not self._on_collect_now:
            return {"error": "Live feed refresh is only available while the NewsBot daemon is running."}
        return await self._on_collect_now()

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
        """Process an incoming natural-language user message and return the assistant reply."""
        self.store.log_imessage("in", sender_handle, user_text)
        prev_id = self.store.get_kv(LAST_INTERACTION_KV_KEY)

        recent_briefs = self.store.get_recent_briefs(limit=2)
        brief_context = ""
        if recent_briefs:
            parts = []
            for b in recent_briefs:
                parts.append(
                    f"Brief #{b.id} ({b.brief_type}, {b.created_at}):\n{b.content_text[:1500]}"
                )
            brief_context = "\n\nRecent briefs you sent the user:\n" + "\n---\n".join(parts)

        system_instruction = CHAT_SYSTEM_PROMPT + brief_context

        try:
            reply_text, new_id = await self.llm.chat_with_tools(
                model=self.cfg.models.chat_model,
                user_message=user_text,
                system_instruction=system_instruction,
                tools=self._tool_definitions(),
                tool_handlers=self._tool_handlers(),
                thinking_level=self.cfg.models.chat_thinking_level,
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
                    thinking_level=self.cfg.models.chat_thinking_level,
                    previous_interaction_id=None,
                )
            else:
                raise

        if new_id:
            self.store.set_kv(LAST_INTERACTION_KV_KEY, new_id)

        return reply_text or "Got it — let me know if you want me to dig into anything."
