"""Fast batch triage & semantic clustering using Gemini Flash + Embeddings."""

from __future__ import annotations

import json
import logging
from typing import Literal

from pydantic import BaseModel, Field

from newsbot.config import NewsBotConfig
from newsbot.db.models import ItemAnalysis, RawItem
from newsbot.db.store import NewsBotStore
from newsbot.pipeline.llm import GeminiClient

logger = logging.getLogger("newsbot.pipeline.triage")

TopicLiteral = Literal[
    "ai",
    "global_politics",
    "local_politics",
    "science_math",
    "discovery",
    "noise",
]


class TriagedItemSchema(BaseModel):
    item_id: int
    topic: TopicLiteral
    importance_score: float = Field(ge=0.0, le=10.0)
    breaking_score: float = Field(ge=0.0, le=10.0)
    novelty_score: float = Field(ge=0.0, le=10.0)
    one_line_summary: str
    why_it_matters: str = ""
    insider_quote: str = ""
    event_label: str = ""


class TriageBatchSchema(BaseModel):
    items: list[TriagedItemSchema]


TRIAGE_SYSTEM_PROMPT = """You are the high-signal news triage engine for NewsBot.
Your job is to filter out social media noise, engagement bait, memes, ads, and repetitive hot takes,
while accurately scoring genuinely important news, insider commentary, and intellectually interesting finds.

Topics:
- "ai": Frontier AI labs, model releases, papers, benchmarks, AI policy, insider researcher commentary.
- "global_politics": Geopolitics, national policy, macroeconomics, elections, major world events.
- "local_politics": News relevant to the user's configured local region/city/state.
- "science_math": Physics, mathematics, biology, medicine, space, engineering breakthroughs.
- "discovery": Thought-provoking essays, philosophy, biohacking, deep educational content.
- "noise": Memes, drama, self-promo, clickbait, vague engagement bait, off-topic chatter.

Scoring calibration (be strict — avoid score inflation!):
- importance_score (0-10): 0-3 noise/trivial, 4-5 minor update, 6-7 solid brief-worthy story, 8-9 major development, 10 historic.
- breaking_score (0-10): Only >= 8.0 for genuinely urgent breaking developments happening right now (e.g., surprise frontier model drop, major geopolitical crisis, landmark ruling/emergency). Routine commentary or older news MUST stay <= 6.5.
- novelty_score (0-10): How intellectually surprising or insight-rich the item is.
- event_label: Short canonical 4-8 word label for the underlying event (so multiple posts about the same event share similar phrasing).
- insider_quote: If the author is a researcher, official, journalist, or VIP sharing a sharp firsthand insight, capture a crisp <= 20-word quote or paraphrase with @handle; otherwise leave empty.
"""


class TriageEngine:
    """Batch-scores untriaged raw items and links them into StoryClusters."""

    def __init__(
        self,
        cfg: NewsBotConfig,
        store: NewsBotStore,
        llm: GeminiClient,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.llm = llm

    async def process_pending(self, batch_size: int = 25, max_batches: int = 4) -> int:
        """Triage pending raw items in batches. Returns total items triaged."""
        total_processed = 0
        recent_feedback = self.store.get_recent_feedback(limit=15)

        for _ in range(max_batches):
            pending = self.store.get_untriaged_items(limit=batch_size)
            if not pending:
                break
            processed = await self._triage_batch(pending, recent_feedback)
            total_processed += processed
            if len(pending) < batch_size:
                break

        return total_processed

    async def _triage_batch(
        self,
        items: list[RawItem],
        recent_feedback: list[str],
    ) -> int:
        payload = [
            {
                "item_id": it.id,
                "source": it.source,
                "author": f"@{it.author_handle}" if it.author_handle else it.author_name,
                "is_vip": it.is_vip,
                "published_at": it.published_at,
                "text": it.text[:1000],
                "quoted_text": it.quoted_text[:400],
                "engagement": it.engagement,
                "hint": it.metadata.get("topic_hint", ""),
            }
            for it in items
            if it.id is not None
        ]

        feedback_block = (
            "\n".join(f"- {fb}" for fb in recent_feedback)
            if recent_feedback
            else "(none yet)"
        )

        prompt = (
            f"User local region: {self.cfg.user.local_region}\n"
            f"User interest notes: {self.cfg.user.interest_notes}\n"
            f"Recent user preference feedback:\n{feedback_block}\n\n"
            f"Triage every item below and return JSON matching the schema:\n"
            f"{json.dumps(payload, ensure_ascii=False)}"
        )

        result = await self.llm.generate_json(
            model=self.cfg.models.triage_model,
            prompt=prompt,
            schema_model=TriageBatchSchema,
            system_instruction=TRIAGE_SYSTEM_PROMPT,
            thinking_level=self.cfg.models.triage_thinking_level,
        )

        by_id = {it.id: it for it in items if it.id is not None}
        valid_results = [r for r in result.items if r.item_id in by_id]

        # Batch-embed non-noise items for semantic StoryCluster matching
        non_noise = [r for r in valid_results if r.topic != "noise"]
        embed_texts = [
            f"{r.event_label}. {r.one_line_summary}".strip() for r in non_noise
        ]
        embeddings = (
            await self.llm.embed_texts(
                model=self.cfg.models.embedding_model,
                texts=embed_texts,
            )
            if embed_texts
            else []
        )
        emb_by_item_id: dict[int, list[float] | None] = {
            r.item_id: (vec if vec else None)
            for r, vec in zip(non_noise, embeddings, strict=False)
        }

        for r in valid_results:
            raw_item = by_id[r.item_id]
            analysis = ItemAnalysis(
                item_id=r.item_id,
                topic=r.topic,
                importance_score=r.importance_score,
                breaking_score=r.breaking_score,
                novelty_score=r.novelty_score,
                one_line_summary=r.one_line_summary,
                why_it_matters=r.why_it_matters,
                insider_quote=r.insider_quote,
                event_label=r.event_label,
                embedding=emb_by_item_id.get(r.item_id),
            )
            topic_weight = float(self.cfg.topics.get(r.topic, 1.0))
            self.store.save_analysis_and_cluster(
                raw_item=raw_item,
                analysis=analysis,
                topic_weight=topic_weight,
            )
            if raw_item.source == "x" and raw_item.author_handle:
                self.store.record_watched_account_signal(
                    raw_item.author_handle,
                    importance_score=r.importance_score,
                    novelty_score=r.novelty_score,
                )

        logger.info(
            "Triaged %d items (%d non-noise)",
            len(valid_results),
            len(non_noise),
        )
        return len(valid_results)
