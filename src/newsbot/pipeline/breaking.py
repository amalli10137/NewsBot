"""Breaking-news interrupt gate with corroboration, VIP, and quiet-hours checks."""

from __future__ import annotations

import logging
from datetime import datetime

from newsbot.config import NewsBotConfig
from newsbot.db.models import StoryCluster
from newsbot.db.store import NewsBotStore

logger = logging.getLogger("newsbot.pipeline.breaking")

TOPIC_BADGES = {
    "ai": "AI",
    "global_politics": "Global Politics",
    "local_politics": "Local Politics",
    "science_math": "Science & Math",
    "discovery": "Discovery",
}


def _parse_hhmm(value: str) -> int:
    """Convert 'HH:MM' into minutes since midnight."""
    hh, mm = value.strip().split(":")
    return int(hh) * 60 + int(mm)


def is_quiet_hours(now_local: datetime, start_hhmm: str, end_hhmm: str) -> bool:
    """Return True if local time falls inside the quiet-hours window (supports overnight wrap)."""
    cur = now_local.hour * 60 + now_local.minute
    start = _parse_hhmm(start_hhmm)
    end = _parse_hhmm(end_hhmm)
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    # Overnight window (e.g., 23:00 -> 07:00)
    return cur >= start or cur < end


class BreakingGate:
    """Evaluates recent StoryClusters and formats immediate breaking alerts."""

    def __init__(self, cfg: NewsBotConfig, store: NewsBotStore) -> None:
        self.cfg = cfg
        self.store = store

    def evaluate_and_format(self, now_local: datetime | None = None) -> list[tuple[int, str]]:
        """Return list of (cluster_id, alert_text) for clusters that pass all breaking rules."""
        if not self.cfg.breaking.enabled:
            return []

        now = now_local or datetime.now(self.cfg.user.tzinfo)
        quiet = is_quiet_hours(
            now,
            self.cfg.schedule.quiet_hours_start,
            self.cfg.schedule.quiet_hours_end,
        )

        bcfg = self.cfg.breaking
        base_floor = min(bcfg.min_breaking_score, bcfg.vip_min_breaking_score)
        candidates = self.store.get_breaking_candidates(
            min_score=base_floor,
            window_minutes=bcfg.corroboration_window_minutes,
        )

        alerts: list[tuple[int, str]] = []
        for cluster in candidates:
            if not self._passes_gate(cluster, quiet):
                continue
            alert_text = self._format_alert(cluster)
            alerts.append((cluster.id, alert_text))
        return alerts

    def _passes_gate(self, cluster: StoryCluster, quiet: bool) -> bool:
        bcfg = self.cfg.breaking
        if quiet:
            if cluster.max_breaking < bcfg.emergency_quiet_hours_score:
                logger.debug(
                    "Cluster %d held due to quiet hours (breaking=%.1f < %.1f)",
                    cluster.id,
                    cluster.max_breaking,
                    bcfg.emergency_quiet_hours_score,
                )
                return False
        else:
            needed = bcfg.vip_min_breaking_score if cluster.has_vip_source else bcfg.min_breaking_score
            if cluster.max_breaking < needed:
                return False

        # Corroboration check: >= N distinct sources/authors OR a Tier-1 VIP primary source
        if not cluster.has_vip_source and cluster.unique_authors < bcfg.min_corroborating_sources:
            logger.debug(
                "Cluster %d held awaiting corroboration (authors=%d < %d)",
                cluster.id,
                cluster.unique_authors,
                bcfg.min_corroborating_sources,
            )
            return False

        return True

    def _format_alert(self, cluster: StoryCluster) -> str:
        items = self.store.get_cluster_items(cluster.id)
        badge = TOPIC_BADGES.get(cluster.topic, cluster.topic.replace("_", " ").title())
        lines = [f"🚨 BREAKING [{badge}]: {cluster.headline}", "", cluster.summary]

        quotes = [
            analysis.insider_quote.strip()
            for _, analysis in items
            if analysis.insider_quote.strip()
        ]
        if quotes:
            lines.append(f"Insider take: {quotes[0]}")

        urls = [raw.canonical_url for raw, _ in items if raw.canonical_url]
        if urls:
            lines.append(urls[0])

        lines.append(f"(Cluster #{cluster.id} · Reply to ask for details)")
        return "\n".join(lines)
