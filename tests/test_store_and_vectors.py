"""Tests for SQLite WAL store, URL canonicalization, FTS5 search, and pure-Python vector clustering."""

from __future__ import annotations

from pathlib import Path

from newsbot.db.models import BriefItem, ItemAnalysis, RawItem
from newsbot.db.store import NewsBotStore, canonicalize_url
from newsbot.db.vectors import blend_centroid, cosine_similarity, pack_embedding, unpack_embedding


def test_canonicalize_url_strips_tracking_params() -> None:
    url = "https://Example.COM/post/123/?utm_source=twitter&s=20&id=42#top"
    assert canonicalize_url(url) == "https://example.com/post/123?id=42"


def test_vector_pack_unpack_and_cosine() -> None:
    v1 = [1.0, 0.0, 0.0]
    v2 = [0.9, 0.1, 0.0]
    blob = pack_embedding(v1)
    unpacked = unpack_embedding(blob)
    assert unpacked is not None
    assert len(unpacked) == 3
    assert cosine_similarity(v1, unpacked) > 0.9999
    assert cosine_similarity(v1, v2) > 0.99
    merged = blend_centroid(v1, v2, existing_count=1)
    assert abs(merged[0] - 0.95) < 1e-6


def test_store_dedup_clustering_fts_and_briefs(tmp_path: Path) -> None:
    store = NewsBotStore(tmp_path / "test.db")
    try:
        items = [
            RawItem(
                source="x",
                external_id="100",
                canonical_url="https://x.com/alice/status/100?s=20",
                author_handle="alice",
                author_name="Alice",
                text="Major frontier AI reasoning model released today with open weights.",
                is_vip=True,
            ),
            # Duplicate canonical URL should be skipped
            RawItem(
                source="rss",
                external_id="dup_url",
                canonical_url="https://x.com/alice/status/100?utm_source=rss",
                author_handle="mirror",
                text="Duplicate copy",
            ),
            RawItem(
                source="x",
                external_id="101",
                canonical_url="https://x.com/bob/status/101",
                author_handle="bob",
                author_name="Bob",
                text="Confirming benchmarks on the new frontier AI reasoning model — huge jump.",
                is_vip=False,
            ),
        ]
        inserted = store.upsert_raw_items(items)
        assert inserted == 2

        pending = store.get_untriaged_items()
        assert len(pending) == 2

        # Save analyses with nearly identical embeddings -> should merge into 1 StoryCluster
        c1 = store.save_analysis_and_cluster(
            pending[0],
            ItemAnalysis(
                item_id=pending[0].id,  # type: ignore[arg-type]
                topic="ai",
                importance_score=9.0,
                breaking_score=8.8,
                novelty_score=8.5,
                one_line_summary="New open-weights frontier reasoning model released.",
                insider_quote="@alice: huge jump on math benchmarks",
                event_label="Frontier open reasoning model release",
                embedding=[0.98, 0.15, 0.05],
            ),
            topic_weight=1.5,
        )
        c2 = store.save_analysis_and_cluster(
            pending[1],
            ItemAnalysis(
                item_id=pending[1].id,  # type: ignore[arg-type]
                topic="ai",
                importance_score=8.2,
                breaking_score=8.4,
                novelty_score=7.5,
                one_line_summary="Independent confirmation of frontier reasoning model benchmarks.",
                event_label="Benchmarks confirmed for new AI model",
                embedding=[0.97, 0.18, 0.06],
            ),
            topic_weight=1.5,
        )
        assert c1 is not None and c1 == c2

        # FTS5 search works
        hits = store.search_items_fts("frontier reasoning")
        assert len(hits) == 2

        # Brief saving and numbered item lookup
        bid = store.save_brief(
            "morning",
            "Morning Brief...",
            [
                BriefItem(
                    item_number=1,
                    cluster_id=c1,
                    topic="ai",
                    headline="Frontier reasoning model drops",
                    summary="Open-weights model beats benchmarks.",
                    urls=["https://x.com/alice/status/100"],
                )
            ],
        )
        assert bid > 0
        lookup = store.get_latest_brief_item(1)
        assert lookup is not None
        assert lookup.cluster_id == c1
        assert len(store.get_cluster_items(c1)) == 2
    finally:
        store.close()
