"""SQLite WAL repository for NewsBot with FTS5 full-text and pure-Python vector search."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from newsbot.db.models import (
    BriefItem,
    BriefRecord,
    CollectorHealth,
    InstagramDmMessage,
    ItemAnalysis,
    RawItem,
    StoryCluster,
    WatchedAccount,
    utc_now_iso,
)
from newsbot.db.vectors import blend_centroid, cosine_similarity, pack_embedding, unpack_embedding

TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "ref_src",
    "s",
    "t",
    "fbclid",
    "gclid",
}


def canonicalize_url(url: str) -> str:
    """Normalize a URL by stripping common tracking query params and fragments."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        filtered_qs = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=False)
            if k.lower() not in TRACKING_QUERY_PARAMS
        ]
        clean_path = parts.path.rstrip("/") or "/"
        return urlunsplit(
            (
                parts.scheme.lower(),
                parts.netloc.lower(),
                clean_path,
                urlencode(filtered_qs),
                "",
            )
        )
    except Exception:
        return raw


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS raw_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    canonical_url TEXT NOT NULL DEFAULT '',
    author_handle TEXT NOT NULL DEFAULT '',
    author_name TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL,
    text TEXT NOT NULL,
    quoted_text TEXT NOT NULL DEFAULT '',
    engagement_json TEXT NOT NULL DEFAULT '{}',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    is_vip INTEGER NOT NULL DEFAULT 0,
    ingested_at TEXT NOT NULL,
    UNIQUE(source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_raw_items_ingested ON raw_items(ingested_at);
CREATE INDEX IF NOT EXISTS idx_raw_items_canonical_url ON raw_items(canonical_url);

CREATE VIRTUAL TABLE IF NOT EXISTS raw_items_fts USING fts5(
    text,
    quoted_text,
    author_handle,
    author_name,
    content='raw_items',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS raw_items_ai AFTER INSERT ON raw_items BEGIN
    INSERT INTO raw_items_fts(rowid, text, quoted_text, author_handle, author_name)
    VALUES (new.id, new.text, new.quoted_text, new.author_handle, new.author_name);
END;

CREATE TRIGGER IF NOT EXISTS raw_items_ad AFTER DELETE ON raw_items BEGIN
    INSERT INTO raw_items_fts(raw_items_fts, rowid, text, quoted_text, author_handle, author_name)
    VALUES ('delete', old.id, old.text, old.quoted_text, old.author_handle, old.author_name);
END;

CREATE TABLE IF NOT EXISTS story_clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    headline TEXT NOT NULL,
    topic TEXT NOT NULL,
    summary TEXT NOT NULL,
    max_importance REAL NOT NULL DEFAULT 0.0,
    max_breaking REAL NOT NULL DEFAULT 0.0,
    weighted_score REAL NOT NULL DEFAULT 0.0,
    source_count INTEGER NOT NULL DEFAULT 1,
    unique_authors INTEGER NOT NULL DEFAULT 1,
    has_vip_source INTEGER NOT NULL DEFAULT 0,
    centroid BLOB,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    alerted_at TEXT,
    last_brief_id INTEGER
);

CREATE INDEX IF NOT EXISTS idx_story_clusters_updated ON story_clusters(updated_at);
CREATE INDEX IF NOT EXISTS idx_story_clusters_topic ON story_clusters(topic);

CREATE TABLE IF NOT EXISTS item_analysis (
    item_id INTEGER PRIMARY KEY REFERENCES raw_items(id) ON DELETE CASCADE,
    topic TEXT NOT NULL,
    importance_score REAL NOT NULL,
    breaking_score REAL NOT NULL,
    novelty_score REAL NOT NULL,
    one_line_summary TEXT NOT NULL,
    why_it_matters TEXT NOT NULL DEFAULT '',
    insider_quote TEXT NOT NULL DEFAULT '',
    event_label TEXT NOT NULL DEFAULT '',
    cluster_id INTEGER REFERENCES story_clusters(id) ON DELETE SET NULL,
    embedding BLOB,
    analyzed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_item_analysis_cluster ON item_analysis(cluster_id);

CREATE TABLE IF NOT EXISTS briefs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brief_type TEXT NOT NULL,
    created_at TEXT NOT NULL,
    content_text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS brief_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brief_id INTEGER NOT NULL REFERENCES briefs(id) ON DELETE CASCADE,
    item_number INTEGER NOT NULL,
    cluster_id INTEGER REFERENCES story_clusters(id) ON DELETE SET NULL,
    topic TEXT NOT NULL,
    headline TEXT NOT NULL,
    summary TEXT NOT NULL,
    urls_json TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_brief_items_brief ON brief_items(brief_id, item_number);

CREATE TABLE IF NOT EXISTS imessage_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    direction TEXT NOT NULL, -- 'in' or 'out'
    handle TEXT NOT NULL,
    text TEXT NOT NULL,
    interaction_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL DEFAULT 'general',
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collector_health (
    collector_name TEXT PRIMARY KEY,
    last_run_at TEXT,
    last_success_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'never_run',
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ig_threads (
    thread_id TEXT PRIMARY KEY,
    thread_title TEXT NOT NULL DEFAULT '',
    sender_username TEXT NOT NULL DEFAULT '',
    is_group INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ig_messages (
    thread_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    sender_username TEXT NOT NULL,
    sender_name TEXT NOT NULL DEFAULT '',
    thread_title TEXT NOT NULL DEFAULT '',
    is_group INTEGER NOT NULL DEFAULT 0,
    item_type TEXT NOT NULL DEFAULT 'text',
    text TEXT NOT NULL,
    timestamp_iso TEXT NOT NULL,
    relayed_at TEXT,
    PRIMARY KEY (thread_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_ig_messages_ts ON ig_messages(timestamp_iso);

CREATE TABLE IF NOT EXISTS watched_accounts (
    handle TEXT PRIMARY KEY,
    origin TEXT NOT NULL DEFAULT 'auto_discovered',
    status TEXT NOT NULL DEFAULT 'watching',
    reason TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT 'general',
    posts_seen INTEGER NOT NULL DEFAULT 0,
    high_signal_posts INTEGER NOT NULL DEFAULT 0,
    avg_importance REAL NOT NULL DEFAULT 0.0,
    discovered_at TEXT NOT NULL,
    last_scraped_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_watched_accounts_status ON watched_accounts(status, last_scraped_at);
"""


class NewsBotStore:
    """Thread/async-safe SQLite WAL store for NewsBot."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ── KV state ──────────────────────────────────────────────────────────────

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO kv_state(key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, utc_now_iso()),
        )
        self._conn.commit()

    # ── Raw Items ─────────────────────────────────────────────────────────────

    def upsert_raw_items(self, items: list[RawItem]) -> int:
        """Insert deduplicated raw items. Returns count of newly inserted rows."""
        inserted = 0
        cur = self._conn.cursor()
        for item in items:
            clean_url = canonicalize_url(item.canonical_url)
            if clean_url:
                dup = cur.execute(
                    "SELECT 1 FROM raw_items WHERE canonical_url = ? LIMIT 1",
                    (clean_url,),
                ).fetchone()
                if dup:
                    continue
            try:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO raw_items (
                        source, external_id, canonical_url, author_handle, author_name,
                        published_at, text, quoted_text, engagement_json, metadata_json,
                        is_vip, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.source,
                        item.external_id,
                        clean_url,
                        item.author_handle,
                        item.author_name,
                        item.published_at,
                        item.text,
                        item.quoted_text,
                        json.dumps(item.engagement),
                        json.dumps(item.metadata),
                        1 if item.is_vip else 0,
                        item.ingested_at,
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
            except sqlite3.Error:
                continue
        self._conn.commit()
        return inserted

    def get_untriaged_items(self, limit: int = 40) -> list[RawItem]:
        rows = self._conn.execute(
            """
            SELECT r.*
            FROM raw_items r
            LEFT JOIN item_analysis a ON a.item_id = r.id
            WHERE a.item_id IS NULL
            ORDER BY r.ingested_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_raw_item(r) for r in rows]

    def get_raw_item(self, item_id: int) -> RawItem | None:
        row = self._conn.execute("SELECT * FROM raw_items WHERE id = ?", (item_id,)).fetchone()
        return self._row_to_raw_item(row) if row else None

    def get_cluster_items(self, cluster_id: int) -> list[tuple[RawItem, ItemAnalysis]]:
        rows = self._conn.execute(
            """
            SELECT r.*, a.topic, a.importance_score, a.breaking_score, a.novelty_score,
                   a.one_line_summary, a.why_it_matters, a.insider_quote, a.event_label,
                   a.cluster_id
            FROM raw_items r
            JOIN item_analysis a ON a.item_id = r.id
            WHERE a.cluster_id = ?
            ORDER BY r.is_vip DESC, a.importance_score DESC, r.published_at DESC
            """,
            (cluster_id,),
        ).fetchall()
        results: list[tuple[RawItem, ItemAnalysis]] = []
        for row in rows:
            raw = self._row_to_raw_item(row)
            analysis = ItemAnalysis(
                item_id=row["id"],
                topic=row["topic"],
                importance_score=row["importance_score"],
                breaking_score=row["breaking_score"],
                novelty_score=row["novelty_score"],
                one_line_summary=row["one_line_summary"],
                why_it_matters=row["why_it_matters"],
                insider_quote=row["insider_quote"],
                event_label=row["event_label"],
                cluster_id=row["cluster_id"],
            )
            results.append((raw, analysis))
        return results

    def search_items_fts(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        safe_q = " ".join(
            f'"{tok}"' for tok in query.replace('"', " ").split() if tok.strip()
        )
        if not safe_q:
            return []
        rows = self._conn.execute(
            """
            SELECT r.id, r.source, r.author_handle, r.published_at, r.canonical_url,
                   r.text, a.topic, a.importance_score, a.one_line_summary
            FROM raw_items_fts f
            JOIN raw_items r ON r.id = f.rowid
            LEFT JOIN item_analysis a ON a.item_id = r.id
            WHERE raw_items_fts MATCH ?
            ORDER BY bm25(raw_items_fts), r.published_at DESC
            LIMIT ?
            """,
            (safe_q, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Triage & Story Clusters ───────────────────────────────────────────────

    def find_matching_cluster(
        self,
        embedding: list[float] | None,
        topic: str,
        event_label: str = "",
        window_hours: int = 36,
        similarity_threshold: float = 0.80,
    ) -> StoryCluster | None:
        cutoff = (datetime.now(UTC) - timedelta(hours=window_hours)).isoformat()
        rows = self._conn.execute(
            """
            SELECT * FROM story_clusters
            WHERE updated_at >= ?
            ORDER BY updated_at DESC
            LIMIT 250
            """,
            (cutoff,),
        ).fetchall()

        norm_label = event_label.strip().lower()
        best_cluster: StoryCluster | None = None
        best_sim = similarity_threshold

        for row in rows:
            cluster = self._row_to_cluster(row)
            if norm_label and cluster.headline.strip().lower() == norm_label:
                return cluster
            if embedding and cluster.centroid:
                sim = cosine_similarity(embedding, cluster.centroid)
                # Slightly stricter threshold across different topics
                eff_threshold = similarity_threshold if cluster.topic == topic else similarity_threshold + 0.05
                if sim >= eff_threshold and sim > best_sim:
                    best_sim = sim
                    best_cluster = cluster

        return best_cluster

    def save_analysis_and_cluster(
        self,
        raw_item: RawItem,
        analysis: ItemAnalysis,
        topic_weight: float = 1.0,
        similarity_threshold: float = 0.80,
    ) -> int | None:
        """Persist ItemAnalysis and attach non-noise items to a StoryCluster."""
        cluster_id: int | None = None
        now_iso = utc_now_iso()

        if analysis.topic != "noise":
            existing = self.find_matching_cluster(
                embedding=analysis.embedding,
                topic=analysis.topic,
                event_label=analysis.event_label,
                similarity_threshold=similarity_threshold,
            )
            vip_bonus = 1.2 if raw_item.is_vip else 0.0
            base_score = analysis.importance_score * topic_weight + vip_bonus

            if existing:
                cluster_id = existing.id
                new_centroid = (
                    blend_centroid(existing.centroid, analysis.embedding, existing.source_count)
                    if analysis.embedding
                    else existing.centroid
                )
                # Count distinct authors including the new item
                author_rows = self._conn.execute(
                    """
                    SELECT COUNT(DISTINCT COALESCE(NULLIF(r.author_handle, ''), r.source))
                    FROM item_analysis a
                    JOIN raw_items r ON r.id = a.item_id
                    WHERE a.cluster_id = ?
                    """,
                    (cluster_id,),
                ).fetchone()
                prev_authors = int(author_rows[0]) if author_rows else existing.unique_authors
                new_count = existing.source_count + 1
                new_authors = max(prev_authors, 1) + (
                    0
                    if self._author_in_cluster(cluster_id, raw_item.author_handle or raw_item.source)
                    else 1
                )
                corroboration_bonus = min(1.5, 0.35 * (new_authors - 1))
                new_weighted = max(existing.weighted_score, base_score) + corroboration_bonus * 0.25
                new_max_imp = max(existing.max_importance, analysis.importance_score)
                new_max_brk = max(existing.max_breaking, analysis.breaking_score)
                has_vip = 1 if (existing.has_vip_source or raw_item.is_vip) else 0

                self._conn.execute(
                    """
                    UPDATE story_clusters
                    SET max_importance = ?,
                        max_breaking = ?,
                        weighted_score = ?,
                        source_count = ?,
                        unique_authors = ?,
                        has_vip_source = ?,
                        centroid = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_max_imp,
                        new_max_brk,
                        new_weighted,
                        new_count,
                        new_authors,
                        has_vip,
                        pack_embedding(new_centroid) if new_centroid else None,
                        now_iso,
                        cluster_id,
                    ),
                )
            else:
                headline = analysis.event_label.strip() or analysis.one_line_summary[:110]
                cur = self._conn.execute(
                    """
                    INSERT INTO story_clusters (
                        headline, topic, summary, max_importance, max_breaking,
                        weighted_score, source_count, unique_authors, has_vip_source,
                        centroid, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?, ?, ?, ?)
                    """,
                    (
                        headline,
                        analysis.topic,
                        analysis.one_line_summary,
                        analysis.importance_score,
                        analysis.breaking_score,
                        base_score,
                        1 if raw_item.is_vip else 0,
                        pack_embedding(analysis.embedding) if analysis.embedding else None,
                        now_iso,
                        now_iso,
                    ),
                )
                cluster_id = int(cur.lastrowid)

        self._conn.execute(
            """
            INSERT OR REPLACE INTO item_analysis (
                item_id, topic, importance_score, breaking_score, novelty_score,
                one_line_summary, why_it_matters, insider_quote, event_label,
                cluster_id, embedding, analyzed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                analysis.item_id,
                analysis.topic,
                analysis.importance_score,
                analysis.breaking_score,
                analysis.novelty_score,
                analysis.one_line_summary,
                analysis.why_it_matters,
                analysis.insider_quote,
                analysis.event_label,
                cluster_id,
                pack_embedding(analysis.embedding) if analysis.embedding else None,
                now_iso,
            ),
        )
        self._conn.commit()
        return cluster_id

    def _author_in_cluster(self, cluster_id: int, author_key: str) -> bool:
        row = self._conn.execute(
            """
            SELECT 1
            FROM item_analysis a
            JOIN raw_items r ON r.id = a.item_id
            WHERE a.cluster_id = ?
              AND LOWER(COALESCE(NULLIF(r.author_handle, ''), r.source)) = LOWER(?)
            LIMIT 1
            """,
            (cluster_id, author_key),
        ).fetchone()
        return row is not None

    def get_breaking_candidates(
        self,
        min_score: float,
        window_minutes: int = 45,
    ) -> list[StoryCluster]:
        cutoff = (datetime.now(UTC) - timedelta(minutes=window_minutes)).isoformat()
        rows = self._conn.execute(
            """
            SELECT * FROM story_clusters
            WHERE alerted_at IS NULL
              AND updated_at >= ?
              AND max_breaking >= ?
              AND topic != 'noise'
            ORDER BY max_breaking DESC, weighted_score DESC
            LIMIT 10
            """,
            (cutoff, min_score),
        ).fetchall()
        return [self._row_to_cluster(r) for r in rows]

    def mark_cluster_alerted(self, cluster_id: int) -> None:
        self._conn.execute(
            "UPDATE story_clusters SET alerted_at = ? WHERE id = ?",
            (utc_now_iso(), cluster_id),
        )
        self._conn.commit()

    def get_clusters_for_brief(
        self,
        since_hours: int = 16,
        limit: int = 20,
        include_already_briefed: bool = False,
    ) -> list[StoryCluster]:
        cutoff = (datetime.now(UTC) - timedelta(hours=since_hours)).isoformat()
        brief_filter = "" if include_already_briefed else "AND last_brief_id IS NULL"
        rows = self._conn.execute(
            f"""
            SELECT * FROM story_clusters
            WHERE updated_at >= ?
              AND topic != 'noise'
              {brief_filter}
            ORDER BY weighted_score DESC, max_importance DESC, updated_at DESC
            LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()
        return [self._row_to_cluster(r) for r in rows]

    def get_discovery_clusters(
        self,
        since_hours: int = 36,
        min_novelty: float = 6.5,
        limit: int = 18,
        include_already_briefed: bool = False,
    ) -> list[StoryCluster]:
        """Select high-novelty educational, YouTube, and curiosity clusters for the Discovery brief."""
        cutoff = (datetime.now(UTC) - timedelta(hours=since_hours)).isoformat()
        brief_filter = "" if include_already_briefed else "AND c.last_brief_id IS NULL"
        rows = self._conn.execute(
            f"""
            SELECT c.*, MAX(a.novelty_score) AS max_novelty,
                   MAX(CASE WHEN r.source = 'youtube' THEN 1 ELSE 0 END) AS has_youtube
            FROM story_clusters c
            JOIN item_analysis a ON a.cluster_id = c.id
            JOIN raw_items r ON r.id = a.item_id
            WHERE c.updated_at >= ?
              AND c.topic != 'noise'
              {brief_filter}
              AND (
                  r.source = 'youtube'
                  OR c.topic = 'discovery'
                  OR a.novelty_score >= ?
              )
            GROUP BY c.id
            ORDER BY has_youtube DESC, max_novelty DESC, c.weighted_score DESC
            LIMIT ?
            """,
            (cutoff, min_novelty, limit),
        ).fetchall()
        return [self._row_to_cluster(r) for r in rows]

    # ── Briefs ────────────────────────────────────────────────────────────────

    def save_brief(
        self,
        brief_type: str,
        content_text: str,
        items: list[BriefItem],
    ) -> int:
        now_iso = utc_now_iso()
        cur = self._conn.execute(
            "INSERT INTO briefs(brief_type, created_at, content_text) VALUES (?, ?, ?)",
            (brief_type, now_iso, content_text),
        )
        brief_id = int(cur.lastrowid)
        for item in items:
            self._conn.execute(
                """
                INSERT INTO brief_items (
                    brief_id, item_number, cluster_id, topic, headline, summary, urls_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    brief_id,
                    item.item_number,
                    item.cluster_id,
                    item.topic,
                    item.headline,
                    item.summary,
                    json.dumps(item.urls),
                ),
            )
            if item.cluster_id is not None:
                self._conn.execute(
                    "UPDATE story_clusters SET last_brief_id = ? WHERE id = ?",
                    (brief_id, item.cluster_id),
                )
        self._conn.commit()
        return brief_id

    def get_latest_brief(self) -> BriefRecord | None:
        briefs = self.get_recent_briefs(limit=1)
        return briefs[0] if briefs else None

    def get_recent_briefs(self, limit: int = 3) -> list[BriefRecord]:
        rows = self._conn.execute(
            "SELECT * FROM briefs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        out: list[BriefRecord] = []
        for row in rows:
            item_rows = self._conn.execute(
                "SELECT * FROM brief_items WHERE brief_id = ? ORDER BY item_number ASC",
                (row["id"],),
            ).fetchall()
            items = [
                BriefItem(
                    item_number=r["item_number"],
                    cluster_id=r["cluster_id"],
                    topic=r["topic"],
                    headline=r["headline"],
                    summary=r["summary"],
                    urls=json.loads(r["urls_json"]),
                )
                for r in item_rows
            ]
            out.append(
                BriefRecord(
                    id=row["id"],
                    brief_type=row["brief_type"],
                    created_at=row["created_at"],
                    content_text=row["content_text"],
                    items=items,
                )
            )
        return out

    def get_latest_brief_item(self, item_number: int) -> BriefItem | None:
        latest = self.get_latest_brief()
        if not latest:
            return None
        for item in latest.items:
            if item.item_number == item_number:
                return item
        return None

    # ── iMessage History & Feedback ───────────────────────────────────────────

    def log_imessage(
        self,
        direction: str,
        handle: str,
        text: str,
        interaction_id: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO imessage_history(direction, handle, text, interaction_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (direction, handle, text, interaction_id, utc_now_iso()),
        )
        self._conn.commit()

    def get_recent_imessages(self, limit: int = 12) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM imessage_history ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def add_feedback(self, note: str, category: str = "general") -> None:
        self._conn.execute(
            "INSERT INTO feedback_events(category, note, created_at) VALUES (?, ?, ?)",
            (category, note.strip(), utc_now_iso()),
        )
        self._conn.commit()

    def get_recent_feedback(self, limit: int = 20) -> list[str]:
        rows = self._conn.execute(
            "SELECT note FROM feedback_events ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [r["note"] for r in rows]

    # ── Collector Health ──────────────────────────────────────────────────────

    def record_collector_run(
        self,
        collector_name: str,
        status: str,
        error_msg: str | None = None,
    ) -> CollectorHealth:
        now_iso = utc_now_iso()
        existing = self.get_collector_health(collector_name)
        if status == "ok":
            failures = 0
            last_success = now_iso
        else:
            failures = (existing.consecutive_failures if existing else 0) + 1
            last_success = existing.last_success_at if existing else None

        self._conn.execute(
            """
            INSERT INTO collector_health (
                collector_name, last_run_at, last_success_at,
                consecutive_failures, status, last_error
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(collector_name) DO UPDATE SET
                last_run_at = excluded.last_run_at,
                last_success_at = excluded.last_success_at,
                consecutive_failures = excluded.consecutive_failures,
                status = excluded.status,
                last_error = excluded.last_error
            """,
            (collector_name, now_iso, last_success, failures, status, error_msg),
        )
        self._conn.commit()
        return self.get_collector_health(collector_name)  # type: ignore[return-value]

    def get_collector_health(self, collector_name: str) -> CollectorHealth | None:
        row = self._conn.execute(
            "SELECT * FROM collector_health WHERE collector_name = ?",
            (collector_name,),
        ).fetchone()
        return self._row_to_health(row) if row else None

    def get_all_collector_health(self) -> list[CollectorHealth]:
        rows = self._conn.execute(
            "SELECT * FROM collector_health ORDER BY collector_name ASC"
        ).fetchall()
        return [self._row_to_health(r) for r in rows]

    # ── Instagram DM Relay State ──────────────────────────────────────────────

    def upsert_ig_thread(
        self,
        thread_id: str,
        thread_title: str,
        sender_username: str,
        is_group: bool,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO ig_threads(thread_id, thread_title, sender_username, is_group, muted, updated_at)
            VALUES (?, ?, ?, ?, 0, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                thread_title = excluded.thread_title,
                sender_username = excluded.sender_username,
                is_group = excluded.is_group,
                updated_at = excluded.updated_at
            """,
            (thread_id, thread_title, sender_username.lower(), 1 if is_group else 0, utc_now_iso()),
        )
        self._conn.commit()

    def is_ig_thread_muted(self, thread_id: str, sender_username: str = "") -> bool:
        row = self._conn.execute(
            """
            SELECT muted FROM ig_threads
            WHERE thread_id = ?
               OR (sender_username != '' AND LOWER(sender_username) = LOWER(?))
            ORDER BY muted DESC
            LIMIT 1
            """,
            (thread_id, sender_username),
        ).fetchone()
        return bool(row["muted"]) if row else False

    def set_ig_mute(self, target: str, muted: bool = True) -> int:
        """Mute/unmute IG threads by thread_id, username, or thread title substring."""
        clean = target.strip().lstrip("@").lower()
        cur = self._conn.execute(
            """
            UPDATE ig_threads
            SET muted = ?, updated_at = ?
            WHERE LOWER(thread_id) = ?
               OR LOWER(sender_username) = ?
               OR LOWER(thread_title) LIKE ?
            """,
            (1 if muted else 0, utc_now_iso(), clean, clean, f"%{clean}%"),
        )
        self._conn.commit()
        return cur.rowcount

    def record_ig_messages(
        self,
        messages: list[InstagramDmMessage],
        *,
        mark_relayed: bool = False,
    ) -> list[InstagramDmMessage]:
        """Insert unseen IG DM messages and return only the newly discovered ones."""
        new_msgs: list[InstagramDmMessage] = []
        relayed_ts = utc_now_iso() if mark_relayed else None
        cur = self._conn.cursor()

        for msg in messages:
            self.upsert_ig_thread(
                msg.thread_id, msg.thread_title, msg.sender_username, msg.is_group
            )
            cur.execute(
                """
                INSERT OR IGNORE INTO ig_messages (
                    thread_id, item_id, sender_username, sender_name, thread_title,
                    is_group, item_type, text, timestamp_iso, relayed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg.thread_id,
                    msg.item_id,
                    msg.sender_username,
                    msg.sender_name,
                    msg.thread_title,
                    1 if msg.is_group else 0,
                    msg.item_type,
                    msg.text,
                    msg.timestamp_iso,
                    relayed_ts,
                ),
            )
            if cur.rowcount > 0:
                new_msgs.append(msg)

        self._conn.commit()
        return new_msgs

    def mark_ig_messages_relayed(self, keys: list[tuple[str, str]]) -> None:
        now_iso = utc_now_iso()
        for thread_id, item_id in keys:
            self._conn.execute(
                "UPDATE ig_messages SET relayed_at = ? WHERE thread_id = ? AND item_id = ?",
                (now_iso, thread_id, item_id),
            )
        self._conn.commit()

    def get_recent_ig_messages(self, limit: int = 15) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT thread_id, item_id, sender_username, sender_name, thread_title,
                   is_group, item_type, text, timestamp_iso, relayed_at
            FROM ig_messages
            ORDER BY timestamp_iso DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Autonomous Watched X Accounts ─────────────────────────────────────────

    def upsert_watched_account(
        self,
        handle: str,
        *,
        origin: str = "auto_discovered",
        status: str = "watching",
        reason: str = "",
        topic: str = "general",
    ) -> WatchedAccount:
        clean = handle.strip().lstrip("@").lower()
        now_iso = utc_now_iso()
        existing = self.get_watched_account(clean)
        if existing:
            # Never auto-re-enable an account the user explicitly muted
            if origin == "auto_discovered" and existing.status == "muted":
                return existing
            new_origin = existing.origin if existing.origin in ("user_added", "vip") and origin == "auto_discovered" else origin
            self._conn.execute(
                """
                UPDATE watched_accounts
                SET origin = ?, status = ?, reason = COALESCE(NULLIF(?, ''), reason),
                    topic = COALESCE(NULLIF(?, ''), topic)
                WHERE handle = ?
                """,
                (new_origin, status, reason, topic, clean),
            )
        else:
            self._conn.execute(
                """
                INSERT INTO watched_accounts (
                    handle, origin, status, reason, topic, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean, origin, status, reason, topic, now_iso),
            )
        self._conn.commit()
        return self.get_watched_account(clean)  # type: ignore[return-value]

    def get_watched_account(self, handle: str) -> WatchedAccount | None:
        clean = handle.strip().lstrip("@").lower()
        row = self._conn.execute(
            "SELECT * FROM watched_accounts WHERE handle = ?", (clean,)
        ).fetchone()
        return self._row_to_watched_account(row) if row else None

    def list_watched_accounts(self, status: str | None = None) -> list[WatchedAccount]:
        if status:
            rows = self._conn.execute(
                """
                SELECT * FROM watched_accounts
                WHERE status = ?
                ORDER BY origin DESC, avg_importance DESC, discovered_at DESC
                """,
                (status,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM watched_accounts ORDER BY status ASC, avg_importance DESC, discovered_at DESC"
            ).fetchall()
        return [self._row_to_watched_account(r) for r in rows]

    def get_due_watched_accounts(self, limit: int = 4) -> list[WatchedAccount]:
        """Return active watched accounts least recently scraped (round-robin rotation)."""
        if limit <= 0:
            return []
        rows = self._conn.execute(
            """
            SELECT * FROM watched_accounts
            WHERE status = 'watching'
            ORDER BY COALESCE(last_scraped_at, '') ASC, discovered_at ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_watched_account(r) for r in rows]

    def mark_watched_account_scraped(self, handle: str) -> None:
        clean = handle.strip().lstrip("@").lower()
        self._conn.execute(
            "UPDATE watched_accounts SET last_scraped_at = ? WHERE handle = ?",
            (utc_now_iso(), clean),
        )
        self._conn.commit()

    def set_watched_account_status(self, handle: str, status: str) -> bool:
        clean = handle.strip().lstrip("@").lower()
        cur = self._conn.execute(
            "UPDATE watched_accounts SET status = ? WHERE handle = ?",
            (status, clean),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def delete_watched_account(self, handle: str) -> bool:
        clean = handle.strip().lstrip("@").lower()
        cur = self._conn.execute("DELETE FROM watched_accounts WHERE handle = ?", (clean,))
        self._conn.commit()
        return cur.rowcount > 0

    def record_watched_account_signal(self, handle: str, importance_score: float, novelty_score: float) -> None:
        """Update rolling signal stats whenever a watched account's post is triaged."""
        clean = handle.strip().lstrip("@").lower()
        acc = self.get_watched_account(clean)
        if not acc:
            return
        new_seen = acc.posts_seen + 1
        is_high = 1 if (importance_score >= 6.5 or novelty_score >= 7.0) else 0
        new_high = acc.high_signal_posts + is_high
        new_avg = ((acc.avg_importance * acc.posts_seen) + importance_score) / new_seen
        self._conn.execute(
            """
            UPDATE watched_accounts
            SET posts_seen = ?, high_signal_posts = ?, avg_importance = ?
            WHERE handle = ?
            """,
            (new_seen, new_high, new_avg, clean),
        )
        self._conn.commit()

    def prune_low_signal_auto_accounts(self, min_posts: int = 12, min_avg_importance: float = 4.2) -> list[str]:
        """Automatically prune auto-discovered accounts whose posts consistently score low."""
        rows = self._conn.execute(
            """
            SELECT handle FROM watched_accounts
            WHERE origin = 'auto_discovered'
              AND status = 'watching'
              AND posts_seen >= ?
              AND avg_importance < ?
              AND high_signal_posts <= 1
            """,
            (min_posts, min_avg_importance),
        ).fetchall()
        pruned = [r["handle"] for r in rows]
        for h in pruned:
            self._conn.execute(
                "UPDATE watched_accounts SET status = 'pruned' WHERE handle = ?", (h,)
            )
        if pruned:
            self._conn.commit()
        return pruned

    def get_organic_x_candidates(self, days: int = 7, limit: int = 25) -> list[dict[str, Any]]:
        """Extract frequently endorsed/quoted/high-scoring X handles not yet watched or muted."""
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        watched_rows = self._conn.execute("SELECT handle FROM watched_accounts").fetchall()
        known = {r["handle"].lower() for r in watched_rows}

        rows = self._conn.execute(
            """
            SELECT r.author_handle, r.metadata_json, r.text,
                   a.topic, a.importance_score, a.novelty_score, a.one_line_summary
            FROM raw_items r
            JOIN item_analysis a ON a.item_id = r.id
            WHERE r.source = 'x'
              AND r.ingested_at >= ?
              AND a.topic != 'noise'
              AND (a.importance_score >= 6.5 OR a.novelty_score >= 7.0)
            ORDER BY a.importance_score DESC
            LIMIT 200
            """,
            (cutoff,),
        ).fetchall()

        candidates: dict[str, dict[str, Any]] = {}

        def _bump(handle: str, via: str, topic: str, score: float, sample: str) -> None:
            h = handle.strip().lstrip("@").lower()
            if not h or h in known or len(h) < 2:
                return
            entry = candidates.setdefault(
                h,
                {
                    "handle": h,
                    "endorsements": 0,
                    "topics": set(),
                    "max_score": 0.0,
                    "via": set(),
                    "sample_summaries": [],
                },
            )
            entry["endorsements"] += 1
            entry["topics"].add(topic)
            entry["max_score"] = max(entry["max_score"], score)
            entry["via"].add(via)
            if sample and len(entry["sample_summaries"]) < 2:
                entry["sample_summaries"].append(sample[:180])

        for r in rows:
            meta = json.loads(r["metadata_json"] or "{}")
            score = max(float(r["importance_score"]), float(r["novelty_score"]))
            summary = str(r["one_line_summary"] or "")
            topic = str(r["topic"] or "general")

            # If a VIP/followed account retweeted this author, they're a prime candidate
            if meta.get("retweeted_by") and r["author_handle"]:
                _bump(r["author_handle"], f"retweeted_by:@{meta['retweeted_by']}", topic, score, summary)

            # Quoted author is another high-signal endorsement
            if meta.get("quoted_author_handle"):
                _bump(meta["quoted_author_handle"], "quoted", topic, score, summary)

        ranked = sorted(
            candidates.values(),
            key=lambda c: (c["endorsements"], c["max_score"]),
            reverse=True,
        )[:limit]
        return [
            {
                "handle": c["handle"],
                "endorsements": c["endorsements"],
                "topics": sorted(c["topics"]),
                "max_score": round(c["max_score"], 1),
                "via": sorted(c["via"]),
                "sample_summaries": c["sample_summaries"],
            }
            for c in ranked
        ]

    def get_stats(self) -> dict[str, int]:
        counts = {}
        for table in (
            "raw_items",
            "item_analysis",
            "story_clusters",
            "briefs",
            "feedback_events",
            "ig_messages",
            "watched_accounts",
        ):
            row = self._conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
            counts[table] = int(row["c"]) if row else 0
        return counts

    # ── Row helpers ───────────────────────────────────────────────────────────

    @staticmethod
    def _row_to_raw_item(row: sqlite3.Row) -> RawItem:
        return RawItem(
            id=row["id"],
            source=row["source"],
            external_id=row["external_id"],
            canonical_url=row["canonical_url"],
            author_handle=row["author_handle"],
            author_name=row["author_name"],
            published_at=row["published_at"],
            text=row["text"],
            quoted_text=row["quoted_text"],
            engagement=json.loads(row["engagement_json"]),
            metadata=json.loads(row["metadata_json"]),
            is_vip=bool(row["is_vip"]),
            ingested_at=row["ingested_at"],
        )

    @staticmethod
    def _row_to_cluster(row: sqlite3.Row) -> StoryCluster:
        return StoryCluster(
            id=row["id"],
            headline=row["headline"],
            topic=row["topic"],
            summary=row["summary"],
            max_importance=row["max_importance"],
            max_breaking=row["max_breaking"],
            weighted_score=row["weighted_score"],
            source_count=row["source_count"],
            unique_authors=row["unique_authors"],
            has_vip_source=bool(row["has_vip_source"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            alerted_at=row["alerted_at"],
            last_brief_id=row["last_brief_id"],
            centroid=unpack_embedding(row["centroid"]),
        )

    @staticmethod
    def _row_to_health(row: sqlite3.Row) -> CollectorHealth:
        return CollectorHealth(
            collector_name=row["collector_name"],
            last_run_at=row["last_run_at"],
            last_success_at=row["last_success_at"],
            consecutive_failures=row["consecutive_failures"],
            status=row["status"],
            last_error=row["last_error"],
        )

    @staticmethod
    def _row_to_watched_account(row: sqlite3.Row) -> WatchedAccount:
        return WatchedAccount(
            handle=row["handle"],
            origin=row["origin"],
            status=row["status"],
            reason=row["reason"],
            topic=row["topic"],
            posts_seen=row["posts_seen"],
            high_signal_posts=row["high_signal_posts"],
            avg_importance=row["avg_importance"],
            discovered_at=row["discovered_at"],
            last_scraped_at=row["last_scraped_at"],
        )
