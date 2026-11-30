"""Tests for autonomous X account discovery, organic candidate mining, and signal pruning."""

from __future__ import annotations

from pathlib import Path

import pytest

from newsbot.config import NewsBotConfig
from newsbot.db.models import ItemAnalysis, RawItem
from newsbot.db.store import NewsBotStore
from newsbot.pipeline.discovery import (
    AccountDiscoveryEngine,
    AccountDiscoverySchema,
    DiscoveredAccountCandidate,
)


class _FakeDiscoveryLLM:
    async def generate_json(self, **_kwargs):  # type: ignore[no-untyped-def]
        return AccountDiscoverySchema(
            accounts=[
                DiscoveredAccountCandidate(
                    handle="dr_quantum",
                    topic="science_math",
                    reason="Frequently quoted by AI and physics researchers for clear technical breakdowns.",
                ),
                DiscoveredAccountCandidate(
                    handle="muted_spammer",
                    topic="ai",
                    reason="Should be ignored because user muted this account.",
                ),
            ]
        )


def test_organic_candidates_rotation_and_signal_pruning(tmp_path: Path) -> None:
    store = NewsBotStore(tmp_path / "radar.db")
    try:
        # Insert high-scoring tweet retweeted by a VIP and quoting another voice
        store.upsert_raw_items(
            [
                RawItem(
                    source="x",
                    external_id="tx1",
                    canonical_url="https://x.com/dr_quantum/status/1",
                    author_handle="dr_quantum",
                    text="Deep dive on scaling laws and mathematical symmetries.",
                    metadata={
                        "retweeted_by": "karpathy",
                        "quoted_author_handle": "policy_wonk",
                    },
                    is_vip=True,
                )
            ]
        )
        pending = store.get_untriaged_items()
        store.save_analysis_and_cluster(
            pending[0],
            ItemAnalysis(
                item_id=pending[0].id,  # type: ignore[arg-type]
                topic="ai",
                importance_score=8.5,
                breaking_score=4.0,
                novelty_score=8.8,
                one_line_summary="Deep mathematical scaling law analysis.",
                event_label="Scaling law symmetry analysis",
            ),
        )

        candidates = store.get_organic_x_candidates()
        handles = {c["handle"] for c in candidates}
        assert "dr_quantum" in handles
        assert "policy_wonk" in handles

        # Watch two accounts and verify round-robin due ordering
        store.upsert_watched_account("alpha_voice", origin="auto_discovered", topic="ai")
        store.upsert_watched_account("beta_voice", origin="auto_discovered", topic="science_math")
        due1 = store.get_due_watched_accounts(limit=1)
        assert len(due1) == 1
        first_handle = due1[0].handle
        store.mark_watched_account_scraped(first_handle)
        due2 = store.get_due_watched_accounts(limit=1)
        assert due2[0].handle != first_handle

        # Simulate 12 low-signal posts for alpha_voice -> auto-pruned
        for _ in range(12):
            store.record_watched_account_signal("alpha_voice", importance_score=2.5, novelty_score=2.0)
        pruned = store.prune_low_signal_auto_accounts(min_posts=12, min_avg_importance=4.2)
        assert "alpha_voice" in pruned
        acc = store.get_watched_account("alpha_voice")
        assert acc is not None and acc.status == "pruned"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_account_discovery_engine_respects_muted_and_adds_new(tmp_path: Path) -> None:
    cfg = NewsBotConfig()
    store = NewsBotStore(tmp_path / "disc_engine.db")
    try:
        # User explicitly muted muted_spammer -> discovery must NOT re-add it
        store.upsert_watched_account("muted_spammer", origin="user_added", status="muted")

        engine = AccountDiscoveryEngine(cfg, store, _FakeDiscoveryLLM())  # type: ignore[arg-type]
        res = await engine.discover_and_prune(topic_focus="science and AI", max_new=3)

        added_handles = [a["handle"] for a in res["added"]]  # type: ignore[index]
        assert "@dr_quantum" in added_handles
        assert "@muted_spammer" not in added_handles

        muted_acc = store.get_watched_account("muted_spammer")
        assert muted_acc is not None and muted_acc.status == "muted"
    finally:
        store.close()
