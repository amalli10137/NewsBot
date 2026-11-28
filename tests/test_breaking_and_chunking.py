"""Tests for breaking-news gate, quiet-hours wrap logic, and smart iMessage chunking."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from newsbot.config import NewsBotConfig
from newsbot.db.models import ItemAnalysis, RawItem
from newsbot.db.store import NewsBotStore
from newsbot.pipeline.breaking import BreakingGate, is_quiet_hours
from newsbot.utils.chunking import chunk_message


def test_quiet_hours_overnight_wrap() -> None:
    tz = ZoneInfo("America/New_York")
    assert is_quiet_hours(datetime(2026, 11, 28, 23, 30, tzinfo=tz), "23:00", "07:00") is True
    assert is_quiet_hours(datetime(2026, 11, 29, 2, 15, tzinfo=tz), "23:00", "07:00") is True
    assert is_quiet_hours(datetime(2026, 11, 29, 7, 0, tzinfo=tz), "23:00", "07:00") is False
    assert is_quiet_hours(datetime(2026, 11, 29, 14, 0, tzinfo=tz), "23:00", "07:00") is False


def test_breaking_gate_corroboration_vip_and_quiet_hours(tmp_path: Path) -> None:
    cfg = NewsBotConfig()
    store = NewsBotStore(tmp_path / "breaking.db")
    try:
        # Non-VIP single source with breaking=8.8 should be HELD awaiting corroboration
        store.upsert_raw_items(
            [
                RawItem(
                    source="x",
                    external_id="single_non_vip",
                    author_handle="random_user",
                    text="Unverified rumor about major policy shift",
                    is_vip=False,
                ),
                RawItem(
                    source="x",
                    external_id="vip_drop",
                    author_handle="lab_lead",
                    canonical_url="https://x.com/lab_lead/status/1",
                    text="We just launched a breakthrough model!",
                    is_vip=True,
                ),
            ]
        )
        items = store.get_untriaged_items()
        store.save_analysis_and_cluster(
            items[0],
            ItemAnalysis(
                item_id=items[0].id,  # type: ignore[arg-type]
                topic="global_politics",
                importance_score=8.5,
                breaking_score=8.8,
                novelty_score=7.0,
                one_line_summary="Unverified rumor.",
                event_label="Unverified policy rumor",
                embedding=[1.0, 0.0, 0.0],
            ),
        )
        vip_cid = store.save_analysis_and_cluster(
            items[1],
            ItemAnalysis(
                item_id=items[1].id,  # type: ignore[arg-type]
                topic="ai",
                importance_score=9.2,
                breaking_score=8.4,
                novelty_score=9.0,
                one_line_summary="Major lab launches breakthrough model.",
                insider_quote="@lab_lead: available now via API",
                event_label="Major lab launches breakthrough model",
                embedding=[0.0, 1.0, 0.0],
            ),
        )

        gate = BreakingGate(cfg, store)
        daytime = datetime(2026, 11, 28, 14, 0, tzinfo=cfg.user.tzinfo)
        day_alerts = gate.evaluate_and_format(now_local=daytime)
        assert len(day_alerts) == 1
        assert day_alerts[0][0] == vip_cid
        assert "BREAKING [AI]" in day_alerts[0][1]

        # During quiet hours, breaking=8.4 (< 9.5 emergency) is suppressed
        nighttime = datetime(2026, 11, 28, 2, 0, tzinfo=cfg.user.tzinfo)
        night_alerts = gate.evaluate_and_format(now_local=nighttime)
        assert night_alerts == []
    finally:
        store.close()


def test_chunk_message_preserves_paragraphs() -> None:
    para1 = "Section 1\n" + ("word " * 40).strip()
    para2 = "Section 2\n" + ("item " * 40).strip()
    text = f"{para1}\n\n{para2}"
    chunks = chunk_message(text, max_chars=250)
    assert len(chunks) == 2
    assert chunks[0].startswith("Section 1")
    assert chunks[1].startswith("Section 2")
