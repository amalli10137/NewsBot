"""Autonomous X account discovery & signal-quality pruning engine.

Discovers high-signal researchers, insiders, journalists, and thinkers the user would
enjoy reading — from the organic retweet/quote graph AND Gemini's domain knowledge —
then tracks them read-only in `watched_accounts` (zero X Follow-bot ban risk) and
automatically prunes accounts whose posts consistently score low.
"""

from __future__ import annotations

import json
import logging

from pydantic import BaseModel, Field

from newsbot.config import NewsBotConfig
from newsbot.db.store import NewsBotStore
from newsbot.pipeline.llm import GeminiClient

logger = logging.getLogger("newsbot.pipeline.discovery")


class DiscoveredAccountCandidate(BaseModel):
    handle: str = Field(description="Exact X handle without @ (lowercase letters, digits, underscores).")
    topic: str = Field(description="Primary topic: ai, global_politics, local_politics, science_math, or discovery.")
    reason: str = Field(description="One crisp sentence explaining why the user would love reading this person.")


class AccountDiscoverySchema(BaseModel):
    accounts: list[DiscoveredAccountCandidate]


DISCOVERY_SYSTEM_PROMPT = """You are NewsBot's talent scout for finding high-signal people on X (Twitter) that the user would love reading.
Your job is to pick real, high-signal, original thinkers — frontier AI researchers/lab insiders, sharp policy/geopolitics analysts,
local reporters, scientists/mathematicians, and intellectually rich writers (philosophy, biohacking, deep essays).

Rules:
- Prioritize organic candidates that were retweeted or quoted in high-scoring posts if they are genuinely high-signal.
- You may also suggest well-known, real, active X handles you are 100% certain exist and match the user's interests/region/topic_focus.
- NEVER invent or guess obscure handles. NEVER pick engagement-bait aggregators, meme pages, or spam accounts.
- Never repeat accounts already in `already_watched_or_muted`.
- Respect the requested `max_new_accounts` cap.
"""


class AccountDiscoveryEngine:
    """Finds new high-signal X accounts to watch read-only and prunes noisy ones."""

    def __init__(
        self,
        cfg: NewsBotConfig,
        store: NewsBotStore,
        llm: GeminiClient,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.llm = llm

    async def discover_and_prune(
        self,
        *,
        topic_focus: str = "",
        max_new: int = 4,
    ) -> dict[str, object]:
        """Prune low-signal auto-watched accounts and discover fresh high-signal voices."""
        pruned = self.store.prune_low_signal_auto_accounts()

        active = self.store.list_watched_accounts(status="watching")
        auto_active = [a for a in active if a.origin == "auto_discovered"]
        cap = self.cfg.collectors.x.max_auto_watched_accounts
        slots_left = max(0, cap - len(auto_active))

        if slots_left == 0 or (not self.cfg.collectors.x.auto_discover_accounts and not topic_focus):
            return {
                "pruned": pruned,
                "added": [],
                "active_watched_count": len(active),
                "note": "At max_auto_watched_accounts capacity." if slots_left == 0 else "Auto-discovery disabled.",
            }

        target_new = min(max_new, slots_left)
        all_known = {a.handle.lower() for a in self.store.list_watched_accounts()}
        all_known.update(h.lower() for h in self.cfg.collectors.x.vip_handles)

        organic = self.store.get_organic_x_candidates(days=10, limit=20)
        recent_feedback = self.store.get_recent_feedback(limit=15)

        prompt = (
            f"Max new accounts to add right now: {target_new}\n"
            f"Specific topic focus requested: {topic_focus or '(broad: match user interests & discovery)'}\n"
            f"User local region: {self.cfg.user.local_region}\n"
            f"User news interests: {self.cfg.user.interest_notes}\n"
            f"User discovery/curiosity interests: {self.cfg.user.discovery_notes}\n"
            f"Recent user preference feedback: {json.dumps(recent_feedback)}\n"
            f"Already watched, VIP, or muted handles (DO NOT REPEAT): {sorted(all_known)}\n"
            f"Organic high-signal candidates endorsed in recent scraped tweets:\n"
            f"{json.dumps(organic, ensure_ascii=False)}"
        )

        result = await self.llm.generate_json(
            model=self.cfg.models.brief_model,
            prompt=prompt,
            schema_model=AccountDiscoverySchema,
            system_instruction=DISCOVERY_SYSTEM_PROMPT,
            thinking_level=self.cfg.models.brief_thinking_level,
        )

        added: list[dict[str, str]] = []
        for cand in result.accounts[:target_new]:
            clean = cand.handle.strip().lstrip("@").lower()
            if not clean or clean in all_known or " " in clean:
                continue
            saved = self.store.upsert_watched_account(
                clean,
                origin="auto_discovered",
                status="watching",
                reason=cand.reason.strip(),
                topic=cand.topic.strip() or "general",
            )
            all_known.add(clean)
            added.append(
                {
                    "handle": f"@{saved.handle}",
                    "topic": saved.topic,
                    "reason": saved.reason,
                }
            )

        logger.info("Account discovery finished: added=%d, pruned=%d", len(added), len(pruned))
        return {
            "pruned": pruned,
            "added": added,
            "active_watched_count": len(self.store.list_watched_accounts(status="watching")),
        }
