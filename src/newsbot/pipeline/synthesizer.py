"""Morning/evening brief synthesis using Gemini Pro with numbered follow-up indexing."""

from __future__ import annotations

import json
import logging
from datetime import datetime

from pydantic import BaseModel, Field

from newsbot.config import NewsBotConfig
from newsbot.db.models import BriefItem, StoryCluster
from newsbot.db.store import NewsBotStore
from newsbot.pipeline.llm import GeminiClient

logger = logging.getLogger("newsbot.pipeline.synthesizer")

SECTION_ORDER = [
    ("ai", "🤖 AI"),
    ("global_politics", "🌍 Global Politics"),
    ("local_politics", "📍 Local Politics"),
    ("science_math", "🔬 Science & Math"),
    ("discovery", "✨ Worth Exploring"),
]


class SynthesizedItemSchema(BaseModel):
    cluster_id: int
    topic: str
    headline: str
    summary: str = Field(description="1-2 crisp sentences synthesizing the story and why it matters.")
    insider_note: str = Field(
        default="",
        description="Short insider commentary/quote from researchers or key accounts if available.",
    )


class SynthesizedBriefSchema(BaseModel):
    opening_line: str = Field(description="One short, natural sentence capturing the overall vibe of the cycle.")
    items: list[SynthesizedItemSchema]


SYNTH_SYSTEM_PROMPT = """You are NewsBot's senior editor writing a concise iMessage news brief.
Your reader quit social media and relies on you for high-signal, zero-fluff updates with the insider edge of X.

Rules:
- Pick the top 5 to 10 most important and interesting distinct clusters (deduplicate overlapping clusters!).
- Keep every item ultra-scannable for mobile iMessage: bold-free clean plain text, 1-2 crisp sentences max.
- When insider commentary or quotes exist from researchers/practitioners/journalists, weave the sharpest take into `insider_note`.
- Do NOT pad weak stories just to hit a quota. If a section has nothing noteworthy, omit it.
- Preserve the exact `cluster_id` from the input for every selected item.
"""

DISCOVERY_SYSTEM_PROMPT = """You are NewsBot's curiosity curator writing the daily "You May Find This Interesting" iMessage brief.
Your reader wants intellectually rich, rabbit-hole-worthy discoveries across mathematics, science, AI,
philosophy, politics, and evidence-based biohacking — including new releases from favorite educational
YouTube creators (like 3Blue1Brown or Veritasium).

Rules:
- Pick up to the requested number of genuinely fascinating items (never pad with generic fluff).
- Always highlight new YouTube releases from subscribed educational channels when present!
- For each item, write a crisp 1-2 sentence hook explaining *why* it's intellectually compelling or worth watching/reading.
- Preserve the exact `cluster_id` from the input for every selected item.
"""


class BriefSynthesizer:
    """Builds, formats, and stores numbered morning/evening/on-demand briefs."""

    def __init__(
        self,
        cfg: NewsBotConfig,
        store: NewsBotStore,
        llm: GeminiClient,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.llm = llm

    async def generate_brief(
        self,
        brief_type: str = "morning",
        since_hours: int = 16,
        include_already_briefed: bool = False,
    ) -> tuple[int, str] | None:
        """Synthesize a brief from top recent clusters, save it, and return (brief_id, text)."""
        clusters = self.store.get_clusters_for_brief(
            since_hours=since_hours,
            limit=22,
            include_already_briefed=include_already_briefed,
        )
        if not clusters:
            logger.info("No eligible story clusters for %s brief", brief_type)
            return None

        cluster_payload = [self._serialize_cluster(c) for c in clusters]
        recent_feedback = self.store.get_recent_feedback(limit=15)
        feedback_block = "\n".join(f"- {f}" for f in recent_feedback) if recent_feedback else "(none)"

        prompt = (
            f"Brief type: {brief_type}\n"
            f"User local region: {self.cfg.user.local_region}\n"
            f"User interest notes: {self.cfg.user.interest_notes}\n"
            f"Recent preference feedback:\n{feedback_block}\n\n"
            f"Candidate story clusters:\n{json.dumps(cluster_payload, ensure_ascii=False)}"
        )

        synth = await self.llm.generate_json(
            model=self.cfg.models.brief_model,
            prompt=prompt,
            schema_model=SynthesizedBriefSchema,
            system_instruction=SYNTH_SYSTEM_PROMPT,
            thinking_level=self.cfg.models.brief_thinking_level,
        )

        if not synth.items:
            return None

        rendered_text, brief_items = self._render_brief(brief_type, synth, clusters)
        brief_id = self.store.save_brief(brief_type, rendered_text, brief_items)
        logger.info("Generated %s brief #%d with %d items", brief_type, brief_id, len(brief_items))
        return brief_id, rendered_text

    async def generate_discovery_brief(
        self,
        since_hours: int = 36,
        include_already_briefed: bool = False,
    ) -> tuple[int, str] | None:
        """Synthesize the daily 'You May Find This Interesting' curiosity & YouTube brief."""
        if not self.cfg.discovery.enabled:
            return None

        clusters = self.store.get_discovery_clusters(
            since_hours=since_hours,
            min_novelty=self.cfg.discovery.min_novelty_score,
            limit=18,
            include_already_briefed=include_already_briefed,
        )
        if not clusters:
            logger.info("No eligible discovery clusters found")
            return None

        cluster_payload = [self._serialize_cluster(c) for c in clusters]
        recent_feedback = self.store.get_recent_feedback(limit=15)
        feedback_block = "\n".join(f"- {f}" for f in recent_feedback) if recent_feedback else "(none)"

        prompt = (
            f"Max items to select: {self.cfg.discovery.max_items_per_brief}\n"
            f"Discovery interests: {self.cfg.user.discovery_notes}\n"
            f"Recent preference feedback:\n{feedback_block}\n\n"
            f"Candidate discovery items & YouTube drops:\n{json.dumps(cluster_payload, ensure_ascii=False)}"
        )

        synth = await self.llm.generate_json(
            model=self.cfg.models.brief_model,
            prompt=prompt,
            schema_model=SynthesizedBriefSchema,
            system_instruction=DISCOVERY_SYSTEM_PROMPT,
            thinking_level=self.cfg.models.brief_thinking_level,
        )
        if not synth.items:
            return None

        rendered_text, brief_items = self._render_discovery_brief(synth, clusters)
        brief_id = self.store.save_brief("discovery", rendered_text, brief_items)
        logger.info("Generated discovery brief #%d with %d items", brief_id, len(brief_items))
        return brief_id, rendered_text

    def _render_discovery_brief(
        self,
        synth: SynthesizedBriefSchema,
        clusters: list[StoryCluster],
    ) -> tuple[str, list[BriefItem]]:
        now = datetime.now(self.cfg.user.tzinfo)
        header = f"✨ You May Find This Interesting — {now.strftime('%a %b %-d')}"
        lines = [header]
        if synth.opening_line.strip():
            lines.append(synth.opening_line.strip())
        lines.append("")

        valid_cluster_ids = {c.id for c in clusters}
        brief_items: list[BriefItem] = []

        for idx, si in enumerate(synth.items[: self.cfg.discovery.max_items_per_brief], start=1):
            cid = si.cluster_id if si.cluster_id in valid_cluster_ids else None
            urls: list[str] = []
            is_yt = False
            if cid is not None:
                for raw, _ in self.store.get_cluster_items(cid):
                    if raw.source == "youtube":
                        is_yt = True
                    if raw.canonical_url and raw.canonical_url not in urls:
                        urls.append(raw.canonical_url)

            prefix = "🎬 " if is_yt else ""
            entry = f"[{idx}] {prefix}{si.headline} — {si.summary}"
            if urls:
                entry += f"\n    {urls[0]}"
            lines.append(entry)

            brief_items.append(
                BriefItem(
                    item_number=idx,
                    cluster_id=cid,
                    topic="discovery",
                    headline=si.headline,
                    summary=si.summary,
                    urls=urls[:5],
                )
            )

        lines.append("")
        lines.append("Just reply naturally if you want to explore any of these or add new creators and topics.")
        return "\n".join(lines), brief_items

    def _serialize_cluster(self, cluster: StoryCluster) -> dict:
        items = self.store.get_cluster_items(cluster.id)[:5]
        return {
            "cluster_id": cluster.id,
            "topic": cluster.topic,
            "headline": cluster.headline,
            "summary": cluster.summary,
            "weighted_score": round(cluster.weighted_score, 2),
            "max_importance": cluster.max_importance,
            "max_breaking": cluster.max_breaking,
            "source_count": cluster.source_count,
            "has_vip": cluster.has_vip_source,
            "sources": [
                {
                    "source": raw.source,
                    "author": f"@{raw.author_handle}" if raw.author_handle else raw.author_name,
                    "is_vip": raw.is_vip,
                    "summary": analysis.one_line_summary,
                    "why_it_matters": analysis.why_it_matters,
                    "insider_quote": analysis.insider_quote,
                    "text_snippet": raw.text[:350],
                }
                for raw, analysis in items
            ],
        }

    def _render_brief(
        self,
        brief_type: str,
        synth: SynthesizedBriefSchema,
        clusters: list[StoryCluster],
    ) -> tuple[str, list[BriefItem]]:
        now = datetime.now(self.cfg.user.tzinfo)
        label = {
            "morning": "Morning Brief",
            "evening": "Evening Brief",
            "on_demand": "News Brief",
        }.get(brief_type, f"{brief_type.title()} Brief")

        header = f"📰 {label} — {now.strftime('%a %b %-d, %-I:%M %p')}"
        lines = [header]
        if synth.opening_line.strip():
            lines.append(synth.opening_line.strip())

        valid_cluster_ids = {c.id for c in clusters}
        grouped: dict[str, list[SynthesizedItemSchema]] = {}
        for it in synth.items:
            topic_key = it.topic if any(k == it.topic for k, _ in SECTION_ORDER) else "discovery"
            grouped.setdefault(topic_key, []).append(it)

        brief_items: list[BriefItem] = []
        counter = 1

        for topic_key, section_title in SECTION_ORDER:
            sec_items = grouped.get(topic_key)
            if not sec_items:
                continue
            lines.append("")
            lines.append(section_title)
            for si in sec_items:
                cid = si.cluster_id if si.cluster_id in valid_cluster_ids else None
                urls: list[str] = []
                if cid is not None:
                    for raw, _ in self.store.get_cluster_items(cid):
                        if raw.canonical_url and raw.canonical_url not in urls:
                            urls.append(raw.canonical_url)

                entry = f"[{counter}] {si.headline} — {si.summary}"
                if si.insider_note.strip():
                    entry += f" ({si.insider_note.strip()})"
                lines.append(entry)

                brief_items.append(
                    BriefItem(
                        item_number=counter,
                        cluster_id=cid,
                        topic=topic_key,
                        headline=si.headline,
                        summary=si.summary,
                        urls=urls[:5],
                    )
                )
                counter += 1

        lines.append("")
        lines.append("Just text me if you want to dig into any of these, grab links, or tweak what I track.")
        return "\n".join(lines), brief_items
