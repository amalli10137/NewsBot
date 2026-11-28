"""Two-way conversational agent for NewsBot (shared by iMessage and terminal chat)."""

from __future__ import annotations

import logging
from typing import Any

from newsbot.config import NewsBotConfig, save_config
from newsbot.db.store import NewsBotStore
from newsbot.pipeline.llm import GeminiClient
from newsbot.pipeline.synthesizer import BriefSynthesizer

logger = logging.getLogger("newsbot.imessage.agent")

LAST_INTERACTION_KV_KEY = "chat_last_interaction_id"

CHAT_SYSTEM_PROMPT = """You are NewsBot, the user's personal AI news and discovery assistant communicating over iMessage.
Be concise, sharp, and conversational — write for a phone screen (short paragraphs, plain text, no giant markdown tables).

Capabilities via your tools:
- Look up full details, source tweets, insider commentary, and URLs for any numbered item `[#]` from the latest brief.
- Look up full details for any breaking alert cluster `#ID`.
- Search the local news archive of recently scraped posts from X, Reddit, and RSS.
- Record preference feedback ("less crypto", "more local Georgia politics") and add/remove X VIP insider handles.
- Check system/collector health status or trigger an on-demand news brief.

Always ground answers about scraped stories in tool results rather than guessing.
"""


class ChatAgent:
    """Interactive Gemini Pro agent with SQLite, preference, and brief tools."""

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
                "description": "Get underlying posts, insider commentary, and URLs for a numbered item from the latest news brief (e.g., item 2).",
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
                "description": "Full-text search across recently collected posts from X, Reddit, and RSS.",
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
                "description": "Save a user taste/curation preference (e.g., 'more frontier AI papers', 'less sports or crypto drama', 'mute @foo').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "note": {
                            "type": "string",
                            "description": "Clear preference rule to guide future triage and briefs.",
                        },
                        "category": {
                            "type": "string",
                            "description": "Category such as 'boost', 'mute', 'topic', or 'schedule'.",
                        },
                    },
                    "required": ["note"],
                },
            },
            {
                "type": "function",
                "name": "update_vip_handle",
                "description": "Add or remove an X handle from the user's VIP insider list (boosted weight and preserved quotes).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["add", "remove", "list"],
                            "description": "Whether to add, remove, or list VIP handles.",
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
        ]

    def _tool_handlers(self) -> dict[str, Any]:
        return {
            "get_brief_item_details": self._tool_get_brief_item_details,
            "get_cluster_details": self._tool_get_cluster_details,
            "search_news_archive": self._tool_search_news_archive,
            "record_preference_feedback": self._tool_record_feedback,
            "update_vip_handle": self._tool_update_vip_handle,
            "get_system_status": self._tool_get_system_status,
            "generate_brief_now": self._tool_generate_brief_now,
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

    def _tool_get_system_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        return {
            "stats": self.store.get_stats(),
            "collectors": [h.model_dump() for h in self.store.get_all_collector_health()],
            "schedule": self.cfg.schedule.model_dump(),
            "local_region": self.cfg.user.local_region,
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
            # If previous_interaction_id expired (>55d or invalid), retry fresh once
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
