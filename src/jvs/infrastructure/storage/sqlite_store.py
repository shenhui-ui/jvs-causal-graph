"""SQLite persistence layer with FTS5 trigram indexing and optional sqlite-vec support."""

from __future__ import annotations

import re
import sqlite3
import struct
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import networkx as nx

from jvs.domain.models import (
    CausalEdge,
    Event,
    EvidenceDoc,
    SourceChunk,
    TimelineEdge,
    TimelineEvent,
    TimelineResult,
)
from jvs.domain.rules import normalize_edge_strength
from jvs.domain.traversal import build_networkx_graph
from jvs.infrastructure.storage.corpus_index import ReadOnlyCorpusIndex

try:
    import sqlite_vec  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover — optional extra
    sqlite_vec = None  # type: ignore[assignment]

_CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
    id TEXT PRIMARY KEY,
    ts TEXT,
    type TEXT,
    subject TEXT,
    action TEXT,
    object TEXT,
    before TEXT,
    after TEXT,
    confidence REAL,
    source_hash TEXT,
    trust_level TEXT,
    evidence_ref TEXT,
    corpus TEXT,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS causal_edges(
    id TEXT PRIMARY KEY,
    from_event TEXT,
    to_event TEXT,
    type TEXT,
    rationale TEXT,
    confidence REAL,
    source_hash TEXT,
    evidence TEXT,
    strength TEXT,
    FOREIGN KEY(from_event) REFERENCES events(id),
    FOREIGN KEY(to_event) REFERENCES events(id)
);
CREATE TABLE IF NOT EXISTS evid_docs(
    hash TEXT PRIMARY KEY,
    path TEXT,
    content TEXT,
    ingested_at TEXT
);
CREATE TABLE IF NOT EXISTS source_chunks(
    chunk_id TEXT PRIMARY KEY,
    source_hash TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    ts TEXT,
    corpus TEXT,
    path TEXT,
    content TEXT NOT NULL,
    char_start INTEGER DEFAULT 0,
    char_end INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jvs_meta(
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS idx_edges_from ON causal_edges(from_event);
CREATE INDEX IF NOT EXISTS idx_edges_to ON causal_edges(to_event);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_subject ON events(subject);
CREATE INDEX IF NOT EXISTS idx_events_corpus ON events(corpus);
CREATE INDEX IF NOT EXISTS idx_events_source_hash ON events(source_hash);
CREATE INDEX IF NOT EXISTS idx_chunks_source_hash ON source_chunks(source_hash);
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    event_id UNINDEXED,
    content,
    tokenize='trigram'
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    source_hash UNINDEXED,
    content,
    tokenize='trigram'
);
"""


def _serialize_f32(vector: Sequence[float]) -> bytes:
    return struct.pack(f"{len(vector)}f", *vector)


def _escape_fts5_term(term: str) -> str:
    cleaned = term.replace('"', '""').strip()
    return f'"{cleaned}"'


_FTS_STOP_TRIGRAMS = frozenset(("为什么", "怎么样", "是什么", "有没有", "能不能"))
_FTS_COMPOUND_TOKEN_RE = re.compile(r"[0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)+")


def _sample_evenly(items: Sequence[str], quota: int) -> list[str]:
    """在超过配额时按等步长均匀抽样，保证覆盖问句首、中、尾全部位置。"""
    if quota <= 0 or not items:
        return []
    n = len(items)
    if n <= quota:
        return list(items)
    if quota == 1:
        return [items[0]]
    chosen: list[str] = []
    seen_idx: set[int] = set()
    step = (n - 1) / (quota - 1)
    for k in range(quota):
        idx = min(n - 1, round(k * step))
        if idx not in seen_idx:
            seen_idx.add(idx)
            chosen.append(items[idx])
    return chosen


def _extract_trigram_terms(
    query: str,
    *,
    max_terms: int = 64,
    legacy_compat: bool = False,
) -> list[str]:
    """提取 >=3 字符的短语、复合实体/版本词与均匀分布的中文 trigram 供 FTS5 MATCH 使用。"""
    if legacy_compat:
        legacy_terms: list[str] = []
        seen_legacy: set[str] = set()

        def _add_legacy(tok: str) -> None:
            if len(tok) >= 3 and tok not in seen_legacy and tok not in _FTS_STOP_TRIGRAMS:
                seen_legacy.add(tok)
                legacy_terms.append(tok)

        for pat in (r"「([^」]{3,30})」", r"【([^】]{3,30})】", r"『([^』]{3,30})』"):
            for m in re.findall(pat, query):
                _add_legacy(m.strip())

        for tok in re.findall(r"[0-9A-Za-z]{3,}", query):
            if not tok.isdigit():
                _add_legacy(tok)

        for cjk_run in re.findall(r"[\u4e00-\u9fff]{3,}", query):
            for i in range(len(cjk_run) - 2):
                _add_legacy(cjk_run[i : i + 3])

        return legacy_terms[:24]

    limit = max(1, int(max_terms))
    priority_terms: list[str] = []
    cjk_terms: list[str] = []
    seen: set[str] = set()

    def _add_priority(tok: str) -> None:
        cleaned = tok.strip()
        if len(cleaned) >= 3 and cleaned not in seen and cleaned not in _FTS_STOP_TRIGRAMS:
            seen.add(cleaned)
            priority_terms.append(cleaned)

    def _add_cjk(tok: str) -> None:
        if len(tok) >= 3 and tok not in seen and tok not in _FTS_STOP_TRIGRAMS:
            seen.add(tok)
            cjk_terms.append(tok)

    # 1. 引号短语优先保留
    for pat in (
        r"「([^」]{3,30})」",
        r"【([^】]{3,30})】",
        r"『([^』]{3,30})』",
        r"“([^”]{3,30})”",
        r'"([^"]{3,30})"',
    ):
        for m in re.findall(pat, query):
            _add_priority(m)

    # 2. 复合英文/版本号/标识符 token（如 v1.2、v2.0、test_chen、HMAC-SHA256、2026-08-26）
    for tok in _FTS_COMPOUND_TOKEN_RE.findall(query):
        if not tok.isdigit():
            _add_priority(tok)

    # 3. 常规字母数字 token（如 Kafka、RocketMQ、250ms、staging）
    for tok in re.findall(r"[0-9A-Za-z]{3,}", query):
        if not tok.isdigit():
            _add_priority(tok)

    # 4. 中文连续片段 trigram
    for cjk_run in re.findall(r"[\u4e00-\u9fff]{3,}", query):
        for i in range(len(cjk_run) - 2):
            _add_cjk(cjk_run[i : i + 3])

    # 配额分配：优先保留高信息量短语/实体词（最多占一半或全保），剩余配额对中文 trigram 均匀分布采样
    if len(priority_terms) + len(cjk_terms) <= limit:
        return priority_terms + cjk_terms

    prio_quota = min(len(priority_terms), max(limit // 2, limit - len(cjk_terms)))
    cjk_quota = max(0, limit - prio_quota)
    return priority_terms[:prio_quota] + _sample_evenly(cjk_terms, cjk_quota)


class SQLiteGraphStore:
    """Indexed SQLite causal graph repository with FTS5 trigram and optional sqlite-vec."""

    def __init__(self, db_path: str | Path, *, read_only: bool = False) -> None:
        self.raw_path = str(db_path)
        self.is_memory = self.raw_path == ":memory:"
        self.db_path = Path(db_path) if not self.is_memory else Path(":memory:")
        self.read_only = read_only
        self._conn: sqlite3.Connection | None = None
        self._vec_loaded = False
        self._cached_event_select_sql: str | None = None
        self._cached_edge_select_sql: str | None = None
        self._cached_has_table: dict[str, bool] = {}

    def __enter__(self) -> SQLiteGraphStore:
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def connect(self) -> sqlite3.Connection:
        """Open (or reuse) the SQLite connection."""
        if self._conn is not None:
            return self._conn

        if self.is_memory:
            conn = sqlite3.connect(":memory:")
        elif self.read_only:
            if not self.db_path.exists():
                raise FileNotFoundError(f"Database file not found: {self.db_path}")
            uri = f"{self.db_path.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path)

        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        if not self.read_only and not self.is_memory:
            conn.execute("PRAGMA journal_mode = WAL;")

        self._vec_loaded = self._try_load_vec(conn)
        self._conn = conn
        return conn

    @staticmethod
    def _try_load_vec(conn: sqlite3.Connection) -> bool:
        if sqlite_vec is None or not hasattr(conn, "enable_load_extension"):
            return False
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _invalidate_schema_cache(self) -> None:
        self._cached_event_select_sql = None
        self._cached_edge_select_sql = None
        self._cached_has_table.clear()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._invalidate_schema_cache()

    def _require_conn(self) -> sqlite3.Connection:
        return self.connect()

    def _has_table(self, name: str) -> bool:
        if self.read_only and name in self._cached_has_table:
            return self._cached_has_table[name]
        conn = self._require_conn()
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')",
            (name,),
        ).fetchone()
        exists = row is not None
        if self.read_only:
            self._cached_has_table[name] = exists
        return exists

    def has_fts(self) -> bool:
        """检查当前数据库是否具备 events_fts 虚表（不修改只读库）。"""
        return self._has_table("events_fts")

    def has_vec(self) -> bool:
        """检查当前数据库是否已加载 sqlite-vec 扩展且存在 events_vec 虚表。"""
        self._require_conn()
        return self._vec_loaded and self._has_table("events_vec")

    def has_source_chunks(self) -> bool:
        """检查当前数据库是否具备 source_chunks 表（不修改只读库）。"""
        return self._has_table("source_chunks")

    def has_chunk_fts(self) -> bool:
        """检查当前数据库是否具备 chunks_fts 虚表（不修改只读库）。"""
        return self._has_table("chunks_fts")

    def event_count(self) -> int:
        """高效返回 events 表总记录数，避免为判断规模而全量反序列化事件。"""
        if not self._has_table("events"):
            return 0
        conn = self._require_conn()
        row = conn.execute("SELECT COUNT(*) FROM events").fetchone()
        return int(row[0]) if row is not None else 0

    def source_chunk_count(self) -> int:
        """高效返回 source_chunks 表总切片数；表不存在时返回 0。"""
        if not self._has_table("source_chunks"):
            return 0
        conn = self._require_conn()
        row = conn.execute("SELECT COUNT(*) FROM source_chunks").fetchone()
        return int(row[0]) if row is not None else 0

    def _event_columns(self) -> set[str]:
        conn = self._require_conn()
        return {row[1] for row in conn.execute("PRAGMA table_info(events)").fetchall()}

    def _edge_columns(self) -> set[str]:
        conn = self._require_conn()
        return {row[1] for row in conn.execute("PRAGMA table_info(causal_edges)").fetchall()}

    def init_db(self) -> None:
        """Create or upgrade schema, indexes, and FTS5 table idempotently."""
        if self.read_only:
            raise RuntimeError("Cannot call init_db() on a read-only store")
        conn = self._require_conn()
        if self._has_table("events"):
            existing = self._event_columns()
            if "corpus" not in existing:
                conn.execute("ALTER TABLE events ADD COLUMN corpus TEXT")
            if "reason" not in existing:
                conn.execute("ALTER TABLE events ADD COLUMN reason TEXT")
        if self._has_table("causal_edges"):
            edge_cols = self._edge_columns()
            if "strength" not in edge_cols:
                conn.execute("ALTER TABLE causal_edges ADD COLUMN strength TEXT")
        conn.executescript(_CORE_SCHEMA)
        conn.commit()
        self._invalidate_schema_cache()

    def ensure_vec_table(self, dimensions: int) -> bool:
        """Ensure sqlite-vec virtual table exists with matching embedding dimensions."""
        if self.read_only or not self._vec_loaded:
            return False
        conn = self._require_conn()
        if self._has_table("events_vec"):
            row = conn.execute(
                "SELECT value FROM jvs_meta WHERE key = 'vec_dimensions'"
            ).fetchone()
            if row is not None and int(row["value"]) != dimensions:
                raise ValueError(
                    f"Existing events_vec dimensions={row['value']} != requested {dimensions}"
                )
            return True
        conn.execute(
            f"CREATE VIRTUAL TABLE events_vec USING vec0("
            f"event_id TEXT PRIMARY KEY, embedding float[{int(dimensions)}])"
        )
        conn.execute(
            "INSERT OR REPLACE INTO jvs_meta(key, value) VALUES('vec_dimensions', ?)",
            (str(dimensions),),
        )
        conn.commit()
        self._invalidate_schema_cache()
        return True

    def rebuild_fts_index(self) -> int:
        """Rebuild the FTS5 trigram index from all events currently in the events table."""
        if self.read_only:
            raise RuntimeError("Cannot rebuild FTS index on a read-only store")
        self.init_db()
        conn = self._require_conn()
        events = self.list_events()
        conn.execute("DELETE FROM events_fts")
        conn.executemany(
            "INSERT INTO events_fts(event_id, content) VALUES (?, ?)",
            [(ev.id, ev.search_text()) for ev in events],
        )
        conn.commit()
        return len(events)

    def rebuild_chunk_fts_index(self) -> int:
        """从 source_chunks 表重建 chunks_fts trigram 全文检索索引。"""
        if self.read_only:
            raise RuntimeError("Cannot rebuild chunk FTS index on a read-only store")
        self.init_db()
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT chunk_id, source_hash, content FROM source_chunks"
        ).fetchall()
        conn.execute("DELETE FROM chunks_fts")
        conn.executemany(
            "INSERT INTO chunks_fts(chunk_id, source_hash, content) VALUES (?, ?, ?)",
            [(r["chunk_id"], r["source_hash"], r["content"]) for r in rows],
        )
        conn.commit()
        return len(rows)

    def ingest_evidence_docs(self, docs: Iterable[EvidenceDoc]) -> int:
        if self.read_only:
            raise RuntimeError("Cannot write to a read-only store")
        conn = self._require_conn()
        inserted = 0
        with conn:
            for doc in docs:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO evid_docs(hash, path, content, ingested_at) "
                    "VALUES (?, ?, ?, ?)",
                    (doc.hash, doc.path, doc.content, doc.ingested_at),
                )
                inserted += cur.rowcount
        return inserted

    def ingest_chunks(
        self,
        chunks: Iterable[SourceChunk],
        *,
        replace_existing: bool = False,
    ) -> dict[str, int]:
        """批量写入原文切片并原子同步 chunks_fts 索引（按 source_hash 防新旧混合）。"""
        if self.read_only:
            raise RuntimeError("Cannot ingest source chunks into a read-only store")
        conn = self._require_conn()
        if not self._has_table("source_chunks"):
            raise RuntimeError("source_chunks table does not exist; call init_db() first")
        stats = {"inserted": 0, "skipped_duplicate": 0, "skipped_invalid": 0}
        has_cfts = self._has_table("chunks_fts")
        chunk_list = list(chunks)
        if not chunk_list:
            return stats

        with conn:
            batch_hashes = list(
                dict.fromkeys(ch.source_hash for ch in chunk_list if ch.source_hash)
            )
            preexisting_hashes: set[str] = set()
            for start in range(0, len(batch_hashes), 800):
                h_batch = batch_hashes[start : start + 800]
                placeholders = ",".join("?" for _ in h_batch)
                rows = conn.execute(
                    f"SELECT DISTINCT source_hash FROM source_chunks "
                    f"WHERE source_hash IN ({placeholders})",
                    h_batch,
                ).fetchall()
                preexisting_hashes.update(r[0] for r in rows)

            if replace_existing and preexisting_hashes:
                to_replace = sorted(preexisting_hashes)
                for start in range(0, len(to_replace), 800):
                    h_batch = to_replace[start : start + 800]
                    placeholders = ",".join("?" for _ in h_batch)
                    if has_cfts:
                        conn.execute(
                            f"DELETE FROM chunks_fts WHERE source_hash IN ({placeholders})",
                            h_batch,
                        )
                    conn.execute(
                        f"DELETE FROM source_chunks WHERE source_hash IN ({placeholders})",
                        h_batch,
                    )
                preexisting_hashes.clear()

            seen_ids: set[str] = set()
            for ch in chunk_list:
                if not ch.chunk_id or not ch.chunk_id.strip() or not ch.content.strip():
                    stats["skipped_invalid"] += 1
                    continue
                if ch.source_hash in preexisting_hashes or ch.chunk_id in seen_ids:
                    stats["skipped_duplicate"] += 1
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM source_chunks WHERE chunk_id = ?", (ch.chunk_id,)
                ).fetchone()
                if exists is not None:
                    stats["skipped_duplicate"] += 1
                    continue
                conn.execute(
                    "INSERT INTO source_chunks("
                    "chunk_id, source_hash, chunk_index, ts, corpus, path, content, "
                    "char_start, char_end) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ch.chunk_id,
                        ch.source_hash,
                        int(ch.chunk_index),
                        ch.ts or "unknown",
                        ch.corpus,
                        ch.path,
                        ch.content,
                        int(ch.char_start),
                        int(ch.char_end),
                    ),
                )
                if has_cfts:
                    conn.execute(
                        "INSERT INTO chunks_fts(chunk_id, source_hash, content) "
                        "VALUES (?, ?, ?)",
                        (ch.chunk_id, ch.source_hash, ch.content),
                    )
                seen_ids.add(ch.chunk_id)
                stats["inserted"] += 1
        return stats

    def ingest_events_and_source(
        self,
        events: Iterable[Event],
        *,
        evidence_doc: EvidenceDoc | None = None,
        chunks: Iterable[SourceChunk] = (),
        replace_existing_chunks: bool = False,
    ) -> dict[str, Any]:
        """在单个 SQLite 事务内原子写入原文文档、原文切片/FTS 与结构化事件/FTS（双轨入库）。"""
        if self.read_only:
            raise RuntimeError("Cannot write to a read-only store")
        conn = self._require_conn()
        ev_stats = {"inserted": 0, "skipped_duplicate": 0, "skipped_no_id": 0}
        chunk_stats = {"inserted": 0, "skipped_duplicate": 0, "skipped_invalid": 0}
        docs_inserted = 0

        has_fts = self._has_table("events_fts")
        has_cfts = self._has_table("chunks_fts")
        has_chunks = self._has_table("source_chunks")
        has_evid_docs = self._has_table("evid_docs")
        cols = self._event_columns()
        has_reason = "reason" in cols
        has_corpus = "corpus" in cols
        chunk_list = list(chunks) if has_chunks else []

        with conn:
            if evidence_doc is not None and has_evid_docs:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO evid_docs(hash, path, content, ingested_at) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        evidence_doc.hash,
                        evidence_doc.path,
                        evidence_doc.content,
                        evidence_doc.ingested_at,
                    ),
                )
                docs_inserted += cur.rowcount

            if has_chunks and chunk_list:
                batch_hashes = list(
                    dict.fromkeys(ch.source_hash for ch in chunk_list if ch.source_hash)
                )
                preexisting_hashes: set[str] = set()
                for start in range(0, len(batch_hashes), 800):
                    h_batch = batch_hashes[start : start + 800]
                    placeholders = ",".join("?" for _ in h_batch)
                    rows = conn.execute(
                        f"SELECT DISTINCT source_hash FROM source_chunks "
                        f"WHERE source_hash IN ({placeholders})",
                        h_batch,
                    ).fetchall()
                    preexisting_hashes.update(r[0] for r in rows)

                if replace_existing_chunks and preexisting_hashes:
                    to_replace = sorted(preexisting_hashes)
                    for start in range(0, len(to_replace), 800):
                        h_batch = to_replace[start : start + 800]
                        placeholders = ",".join("?" for _ in h_batch)
                        if has_cfts:
                            conn.execute(
                                f"DELETE FROM chunks_fts WHERE source_hash IN ({placeholders})",
                                h_batch,
                            )
                        conn.execute(
                            f"DELETE FROM source_chunks WHERE source_hash IN ({placeholders})",
                            h_batch,
                        )
                    preexisting_hashes.clear()

                seen_cids: set[str] = set()
                for ch in chunk_list:
                    if not ch.chunk_id or not ch.chunk_id.strip() or not ch.content.strip():
                        chunk_stats["skipped_invalid"] += 1
                        continue
                    if ch.source_hash in preexisting_hashes or ch.chunk_id in seen_cids:
                        chunk_stats["skipped_duplicate"] += 1
                        continue
                    exists = conn.execute(
                        "SELECT 1 FROM source_chunks WHERE chunk_id = ?", (ch.chunk_id,)
                    ).fetchone()
                    if exists is not None:
                        chunk_stats["skipped_duplicate"] += 1
                        continue
                    conn.execute(
                        "INSERT INTO source_chunks("
                        "chunk_id, source_hash, chunk_index, ts, corpus, path, content, "
                        "char_start, char_end) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            ch.chunk_id,
                            ch.source_hash,
                            int(ch.chunk_index),
                            ch.ts or "unknown",
                            ch.corpus,
                            ch.path,
                            ch.content,
                            int(ch.char_start),
                            int(ch.char_end),
                        ),
                    )
                    if has_cfts:
                        conn.execute(
                            "INSERT INTO chunks_fts(chunk_id, source_hash, content) "
                            "VALUES (?, ?, ?)",
                            (ch.chunk_id, ch.source_hash, ch.content),
                        )
                    seen_cids.add(ch.chunk_id)
                    chunk_stats["inserted"] += 1

            for ev in events:
                if not ev.id or not ev.id.strip():
                    ev_stats["skipped_no_id"] += 1
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM events WHERE id = ?", (ev.id,)
                ).fetchone()
                if exists is not None:
                    ev_stats["skipped_duplicate"] += 1
                    continue

                ts = ev.ts.strip() if ev.ts and ev.ts.strip() else "unknown"
                ev_type = str(ev.type) if ev.type is not None else None
                trust = str(ev.trust_level) if ev.trust_level is not None else None

                field_names = [
                    "id",
                    "ts",
                    "type",
                    "subject",
                    "action",
                    "object",
                    "before",
                    "after",
                    "confidence",
                    "source_hash",
                    "trust_level",
                    "evidence_ref",
                ]
                values: list[Any] = [
                    ev.id,
                    ts,
                    ev_type,
                    ev.subject,
                    ev.action,
                    ev.object,
                    ev.before,
                    ev.after,
                    ev.confidence,
                    ev.source_hash,
                    trust,
                    ev.evidence_ref,
                ]
                if has_corpus:
                    field_names.append("corpus")
                    values.append(ev.corpus)
                if has_reason:
                    field_names.append("reason")
                    values.append(ev.reason)

                placeholders = ",".join("?" for _ in field_names)
                conn.execute(
                    f"INSERT INTO events({','.join(field_names)}) VALUES({placeholders})",
                    values,
                )
                if has_fts:
                    conn.execute(
                        "INSERT INTO events_fts(event_id, content) VALUES (?, ?)",
                        (ev.id, ev.search_text()),
                    )
                ev_stats["inserted"] += 1

        return {
            "event_stats": ev_stats,
            "chunk_stats": chunk_stats,
            "evidence_docs_inserted": docs_inserted,
        }

    def ingest_events(self, events: Iterable[Event]) -> dict[str, int]:
        """Batch-insert events into SQLite and sync FTS5 trigram index atomically."""
        if self.read_only:
            raise RuntimeError("Cannot ingest events into a read-only store")
        conn = self._require_conn()
        stats = {"inserted": 0, "skipped_duplicate": 0, "skipped_no_id": 0}
        has_fts = self._has_table("events_fts")
        cols = self._event_columns()
        has_reason = "reason" in cols
        has_corpus = "corpus" in cols

        with conn:
            for ev in events:
                if not ev.id or not ev.id.strip():
                    stats["skipped_no_id"] += 1
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM events WHERE id = ?", (ev.id,)
                ).fetchone()
                if exists is not None:
                    stats["skipped_duplicate"] += 1
                    continue

                ts = ev.ts.strip() if ev.ts and ev.ts.strip() else "unknown"
                ev_type = str(ev.type) if ev.type is not None else None
                trust = str(ev.trust_level) if ev.trust_level is not None else None

                field_names = [
                    "id",
                    "ts",
                    "type",
                    "subject",
                    "action",
                    "object",
                    "before",
                    "after",
                    "confidence",
                    "source_hash",
                    "trust_level",
                    "evidence_ref",
                ]
                values: list[Any] = [
                    ev.id,
                    ts,
                    ev_type,
                    ev.subject,
                    ev.action,
                    ev.object,
                    ev.before,
                    ev.after,
                    ev.confidence,
                    ev.source_hash,
                    trust,
                    ev.evidence_ref,
                ]
                if has_corpus:
                    field_names.append("corpus")
                    values.append(ev.corpus)
                if has_reason:
                    field_names.append("reason")
                    values.append(ev.reason)

                placeholders = ",".join("?" for _ in field_names)
                conn.execute(
                    f"INSERT INTO events({','.join(field_names)}) VALUES({placeholders})",
                    values,
                )
                if has_fts:
                    conn.execute(
                        "INSERT INTO events_fts(event_id, content) VALUES (?, ?)",
                        (ev.id, ev.search_text()),
                    )
                stats["inserted"] += 1
        return stats

    def enrich_event_reason(self, event_id: str, reason: str) -> bool:
        """无损补全既有事件缺失的 reason 字段，并原子同步 events_fts（不覆盖已有 reason）。"""
        if self.read_only:
            raise RuntimeError("Cannot enrich event reason on a read-only store")
        cleaned = (reason or "").strip()
        if not event_id or not cleaned:
            return False
        conn = self._require_conn()
        if not self._has_table("events"):
            return False
        cols = self._event_columns()
        if "reason" not in cols:
            return False

        ev = self.get_event(event_id)
        if ev is None or (ev.reason and ev.reason.strip()):
            return False

        updated_ev = ev.model_copy(update={"reason": cleaned})
        has_fts = self._has_table("events_fts")
        with conn:
            cur = conn.execute(
                "UPDATE events SET reason = ? "
                "WHERE id = ? AND (reason IS NULL OR TRIM(reason) = '')",
                (cleaned, event_id),
            )
            if cur.rowcount <= 0:
                return False
            if has_fts:
                conn.execute("DELETE FROM events_fts WHERE event_id = ?", (event_id,))
                conn.execute(
                    "INSERT INTO events_fts(event_id, content) VALUES (?, ?)",
                    (event_id, updated_ev.search_text()),
                )
        return True

    def ingest_edges(
        self,
        edges: Iterable[CausalEdge],
        *,
        conf_gate: float = 0.6,
        apply_gate: bool = True,
    ) -> dict[str, int]:
        """Batch-insert causal edges with endpoint checks and confidence-gate normalization."""
        if self.read_only:
            raise RuntimeError("Cannot ingest edges into a read-only store")
        conn = self._require_conn()
        stats = {
            "inserted": 0,
            "skipped_duplicate": 0,
            "skipped_missing_endpoint": 0,
            "skipped_no_id": 0,
            "relabeled_pending": 0,
            "gated_conf_none": 0,
            "gated_strength_conflict": 0,
            "gated_strength_missing": 0,
        }
        warnings: list[str] = []

        with conn:
            for edge in edges:
                if not edge.id or not edge.id.strip():
                    stats["skipped_no_id"] += 1
                    continue
                if conn.execute(
                    "SELECT 1 FROM causal_edges WHERE id = ?", (edge.id,)
                ).fetchone():
                    stats["skipped_duplicate"] += 1
                    continue
                fe_ok = conn.execute(
                    "SELECT 1 FROM events WHERE id = ?", (edge.from_event,)
                ).fetchone()
                te_ok = conn.execute(
                    "SELECT 1 FROM events WHERE id = ?", (edge.to_event,)
                ).fetchone()
                if fe_ok is None or te_ok is None:
                    stats["skipped_missing_endpoint"] += 1
                    continue

                if apply_gate:
                    norm_strength, delta, warning = normalize_edge_strength(edge, conf_gate)
                    for k, v in delta.items():
                        stats[k] += v
                    if warning:
                        warnings.append(warning)
                    strength_val: str | None = norm_strength.value
                else:
                    strength_val = str(edge.strength) if edge.strength is not None else None

                edge_type = str(edge.type) if edge.type is not None else None
                conn.execute(
                    "INSERT INTO causal_edges(id, from_event, to_event, type, rationale, "
                    "confidence, source_hash, evidence, strength) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        edge.id,
                        edge.from_event,
                        edge.to_event,
                        edge_type,
                        edge.rationale,
                        edge.confidence,
                        edge.source_hash,
                        edge.evidence,
                        strength_val,
                    ),
                )
                stats["inserted"] += 1
        return stats

    def _event_select_sql(self) -> str:
        if self._cached_event_select_sql is not None:
            return self._cached_event_select_sql
        cols = self._event_columns()
        base = [
            "id",
            "ts",
            "type",
            "subject",
            "action",
            "object",
            "before",
            "after",
            "confidence",
            "source_hash",
            "trust_level",
            "evidence_ref",
        ]
        if "corpus" in cols:
            base.append("corpus")
        if "reason" in cols:
            base.append("reason")
        sql = ", ".join(base)
        self._cached_event_select_sql = sql
        return sql

    def _edge_select_sql(self) -> str:
        if self._cached_edge_select_sql is not None:
            return self._cached_edge_select_sql
        cols = self._edge_columns()
        strength_col = "strength" if "strength" in cols else "NULL AS strength"
        sql = (
            "id, from_event, to_event, type, rationale, confidence, "
            f"source_hash, evidence, {strength_col}"
        )
        self._cached_edge_select_sql = sql
        return sql

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> Event:
        data = dict(row)
        if not data.get("ts"):
            data["ts"] = "unknown"
        return Event.model_validate(data)

    @staticmethod
    def _edge_from_row(row: sqlite3.Row) -> CausalEdge:
        data = dict(row)
        if not data.get("id"):
            data["id"] = f"legacy:{data.get('from_event')}->{data.get('to_event')}"
        return CausalEdge.model_validate(data)

    def get_event(self, event_id: str) -> Event | None:
        conn = self._require_conn()
        row = conn.execute(
            f"SELECT {self._event_select_sql()} FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
        return self._event_from_row(row) if row is not None else None

    def get_events_by_ids(self, event_ids: Sequence[str]) -> dict[str, Event]:
        if not event_ids:
            return {}
        conn = self._require_conn()
        out: dict[str, Event] = {}
        unique_ids = list(dict.fromkeys(event_ids))
        sql_cols = self._event_select_sql()
        for start in range(0, len(unique_ids), 800):
            batch = unique_ids[start : start + 800]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT {sql_cols} FROM events WHERE id IN ({placeholders})",
                batch,
            ).fetchall()
            for row in rows:
                out[row["id"]] = self._event_from_row(row)
        return out

    def get_events_by_source_hashes(self, source_hashes: Sequence[str]) -> list[Event]:
        """按 source_hash 批量反查对应事件列表（兼容历史库与大批量分批查询）。"""
        unique_hashes = list(dict.fromkeys(h for h in source_hashes if h))
        if not unique_hashes:
            return []
        conn = self._require_conn()
        sql_cols = self._event_select_sql()
        events: list[Event] = []
        for start in range(0, len(unique_hashes), 800):
            batch = unique_hashes[start : start + 800]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT {sql_cols} FROM events WHERE source_hash IN ({placeholders})",
                batch,
            ).fetchall()
            events.extend(self._event_from_row(row) for row in rows)
        return events

    @staticmethod
    def _chunk_from_row(row: sqlite3.Row, *, score: float = 0.0) -> SourceChunk:
        data = dict(row)
        if not data.get("ts"):
            data["ts"] = "unknown"
        data["score"] = score
        return SourceChunk.model_validate(data)

    def get_chunks_by_source_hashes(self, source_hashes: Sequence[str]) -> list[SourceChunk]:
        """按 source_hash 列表从 source_chunks 表回表切片；表不存在时静默返回空列表。"""
        unique_hashes = list(dict.fromkeys(h for h in source_hashes if h))
        if not unique_hashes or not self._has_table("source_chunks"):
            return []
        conn = self._require_conn()
        by_hash: dict[str, list[SourceChunk]] = {}
        for start in range(0, len(unique_hashes), 800):
            batch = unique_hashes[start : start + 800]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                "SELECT chunk_id, source_hash, chunk_index, ts, corpus, path, content, "
                "char_start, char_end FROM source_chunks "
                f"WHERE source_hash IN ({placeholders}) ORDER BY source_hash, chunk_index",
                batch,
            ).fetchall()
            for row in rows:
                ch = self._chunk_from_row(row)
                by_hash.setdefault(ch.source_hash, []).append(ch)
        ordered: list[SourceChunk] = []
        for h in unique_hashes:
            ordered.extend(by_hash.get(h, ()))
        return ordered

    def list_source_chunks(self, *, limit: int | None = None) -> list[SourceChunk]:
        """读取 source_chunks 表切片列表；表不存在时返回空列表。"""
        if not self._has_table("source_chunks"):
            return []
        conn = self._require_conn()
        sql = (
            "SELECT chunk_id, source_hash, chunk_index, ts, corpus, path, content, "
            "char_start, char_end FROM source_chunks ORDER BY source_hash, chunk_index"
        )
        if limit is not None and limit > 0:
            rows = conn.execute(f"{sql} LIMIT ?", (int(limit),)).fetchall()
        else:
            rows = conn.execute(sql).fetchall()
        return [self._chunk_from_row(r) for r in rows]

    def get_evidence_docs_by_hashes(self, source_hashes: Sequence[str]) -> list[EvidenceDoc]:
        """按 source_hash 列表查询 evid_docs 表；表不存在时静默返回空列表。"""
        unique_hashes = list(dict.fromkeys(h for h in source_hashes if h))
        if not unique_hashes or not self._has_table("evid_docs"):
            return []
        conn = self._require_conn()
        by_hash: dict[str, EvidenceDoc] = {}
        for start in range(0, len(unique_hashes), 800):
            batch = unique_hashes[start : start + 800]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                "SELECT hash, path, content, ingested_at FROM evid_docs "
                f"WHERE hash IN ({placeholders})",
                batch,
            ).fetchall()
            for row in rows:
                doc = EvidenceDoc.model_validate(dict(row))
                by_hash[doc.hash] = doc
        return [by_hash[h] for h in unique_hashes if h in by_hash]

    def list_evidence_docs(self, *, limit: int | None = None) -> list[EvidenceDoc]:
        """读取 evid_docs 表文档列表；表不存在时返回空列表。"""
        if not self._has_table("evid_docs"):
            return []
        conn = self._require_conn()
        sql = "SELECT hash, path, content, ingested_at FROM evid_docs"
        if limit is not None and limit > 0:
            rows = conn.execute(f"{sql} LIMIT ?", (int(limit),)).fetchall()
        else:
            rows = conn.execute(sql).fetchall()
        return [EvidenceDoc.model_validate(dict(r)) for r in rows]

    def get_events_by_scope(self, scope: str) -> list[Event]:
        """按 corpus/source_hash 索引查询同作用域事件（消除大库 temporal_neighbors 全表扫描）。"""
        if not scope or not self._has_table("events"):
            return []
        conn = self._require_conn()
        cols = self._event_columns()
        sql_cols = self._event_select_sql()
        if "corpus" in cols:
            rows = conn.execute(
                f"SELECT {sql_cols} FROM events "
                "WHERE corpus = ? OR (COALESCE(corpus, '') = '' AND source_hash = ?)",
                (scope, scope),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {sql_cols} FROM events WHERE source_hash = ?",
                (scope,),
            ).fetchall()
        return [self._event_from_row(r) for r in rows]

    @staticmethod
    def _escape_like_pattern(term: str) -> str:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def search_like_fallback(self, query: str, *, limit: int = 50) -> list[Event]:
        """面向大库极短查询（无 3-gram）的受限 LIKE 兜底，严格转义通配符并支持多词拆分。"""
        raw = (query or "").strip()
        if not raw or limit <= 0 or not self._has_table("events"):
            return []
        raw_tokens = [
            tok.strip()[:12]
            for tok in re.split(r"[\s,，。？！?!、:：；;()（）「」【】『』\"']+", raw)
            if tok.strip()
        ]
        if not raw_tokens:
            raw_tokens = [raw[:12]]
        tokens = list(dict.fromkeys(raw_tokens))[:4]

        conn = self._require_conn()
        cols = self._event_columns()
        match_cols = ["subject", "object", "after", "before", "action"]
        if "reason" in cols:
            match_cols.append("reason")

        token_clauses: list[str] = []
        params: list[Any] = []
        for tok in tokens:
            pat = self._escape_like_pattern(tok)
            col_or = " OR ".join(f"COALESCE({c}, '') LIKE ? ESCAPE '\\'" for c in match_cols)
            token_clauses.append(f"({col_or})")
            params.extend(pat for _ in match_cols)

        where = " OR ".join(token_clauses)
        params.append(int(limit))
        rows = conn.execute(
            f"SELECT {self._event_select_sql()} FROM events WHERE {where} LIMIT ?",
            params,
        ).fetchall()
        return [self._event_from_row(r) for r in rows]

    def list_events(self) -> list[Event]:
        conn = self._require_conn()
        rows = conn.execute(
            f"SELECT {self._event_select_sql()} FROM events"
        ).fetchall()
        return [self._event_from_row(row) for row in rows]

    def list_edges(self) -> list[CausalEdge]:
        conn = self._require_conn()
        rows = conn.execute(
            f"SELECT {self._edge_select_sql()} FROM causal_edges"
        ).fetchall()
        return [self._edge_from_row(row) for row in rows]

    def get_incident_edges(self, event_id: str) -> list[CausalEdge]:
        """Indexed lookup for all outgoing and incoming edges attached to `event_id`."""
        conn = self._require_conn()
        sql = self._edge_select_sql()
        rows = conn.execute(
            f"SELECT {sql} FROM causal_edges WHERE from_event = ? "
            f"UNION "
            f"SELECT {sql} FROM causal_edges WHERE to_event = ?",
            (event_id, event_id),
        ).fetchall()
        return [self._edge_from_row(row) for row in rows]

    def timeline(
        self,
        *,
        subject: str | None = None,
        from_ts: str | None = None,
        to_ts: str | None = None,
    ) -> TimelineResult:
        """Query chronological event timeline with exact subject and edge annotations."""
        if subject is not None and not subject.strip():
            raise ValueError("subject cannot be empty or whitespace; pass None to disable filter")

        conn = self._require_conn()
        clauses: list[str] = []
        params: list[Any] = []
        if subject is not None:
            clauses.append("subject = ?")
            params.append(subject)
        if from_ts is not None:
            clauses.append("(ts = 'unknown' OR ts >= ?)")
            params.append(from_ts)
        if to_ts is not None:
            clauses.append("(ts = 'unknown' OR ts <= ?)")
            params.append(to_ts)

        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        ev_rows = conn.execute(
            f"SELECT {self._event_select_sql()} FROM events{where}",
            params,
        ).fetchall()
        events = [self._event_from_row(r) for r in ev_rows]
        if not events:
            return TimelineResult(
                ok=True, subject=subject, from_ts=from_ts, to_ts=to_ts, events=[]
            )

        ev_ids = [ev.id for ev in events]
        placeholders = ",".join("?" for _ in ev_ids)
        edge_rows = conn.execute(
            f"SELECT {self._edge_select_sql()} FROM causal_edges "
            f"WHERE from_event IN ({placeholders}) OR to_event IN ({placeholders})",
            ev_ids + ev_ids,
        ).fetchall()
        by_node: dict[str, list[TimelineEdge]] = {eid: [] for eid in ev_ids}
        for r in edge_rows:
            edge = self._edge_from_row(r)
            if edge.from_event in by_node:
                by_node[edge.from_event].append(
                    TimelineEdge(
                        edge_id=edge.id,
                        direction="out",
                        from_event=edge.from_event,
                        to_event=edge.to_event,
                        type=edge.type,
                        rationale=edge.rationale,
                        confidence=edge.confidence,
                    )
                )
            if edge.to_event in by_node:
                by_node[edge.to_event].append(
                    TimelineEdge(
                        edge_id=edge.id,
                        direction="in",
                        from_event=edge.from_event,
                        to_event=edge.to_event,
                        type=edge.type,
                        rationale=edge.rationale,
                        confidence=edge.confidence,
                    )
                )

        events.sort(key=lambda ev: (ev.ts == "unknown", ev.ts, ev.id))
        items = [TimelineEvent(event=ev, edges=by_node.get(ev.id, [])) for ev in events]
        return TimelineResult(
            ok=True,
            subject=subject,
            from_ts=from_ts,
            to_ts=to_ts,
            events=items,
        )

    def search_fts(
        self,
        query: str,
        *,
        limit: int = 20,
        max_terms: int = 64,
        legacy_compat: bool = False,
    ) -> list[tuple[Event, float]]:
        """使用 FTS5 trigram BM25 检索事件，支持参数化词项上限与 v2.0.1 兼容模式。"""
        if not query.strip() or not self._has_table("events_fts"):
            return []
        terms = _extract_trigram_terms(
            query, max_terms=max_terms, legacy_compat=legacy_compat
        )
        if not terms:
            return []
        fts_query = " OR ".join(_escape_fts5_term(t) for t in terms)
        conn = self._require_conn()
        try:
            rows = conn.execute(
                "SELECT event_id, bm25(events_fts) AS rank "
                "FROM events_fts WHERE events_fts MATCH ? "
                "ORDER BY rank LIMIT ?",
                (fts_query, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        if not rows:
            return []
        events_map = self.get_events_by_ids([r["event_id"] for r in rows])
        hits: list[tuple[Event, float]] = []
        for row in rows:
            ev = events_map.get(row["event_id"])
            if ev is not None:
                # FTS5 bm25() 返回负值，越负表示匹配度越高
                hits.append((ev, float(-row["rank"])))
        return hits

    def search_chunks_fts(
        self,
        query: str,
        *,
        limit: int = 20,
        max_terms: int = 64,
    ) -> list[tuple[SourceChunk, float]]:
        """使用 chunks_fts trigram BM25 检索原文切片；表不存在时静默返回空列表。"""
        if (
            not query.strip()
            or limit <= 0
            or not self._has_table("chunks_fts")
            or not self._has_table("source_chunks")
        ):
            return []
        terms = _extract_trigram_terms(query, max_terms=max_terms, legacy_compat=False)
        if not terms:
            return []
        fts_query = " OR ".join(_escape_fts5_term(t) for t in terms)
        conn = self._require_conn()
        try:
            rows = conn.execute(
                "SELECT chunk_id, bm25(chunks_fts) AS rank "
                "FROM chunks_fts WHERE chunks_fts MATCH ? "
                "ORDER BY rank LIMIT ?",
                (fts_query, int(limit)),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        if not rows:
            return []

        chunk_ids = list(dict.fromkeys(r["chunk_id"] for r in rows))
        chunks_map: dict[str, sqlite3.Row] = {}
        for start in range(0, len(chunk_ids), 800):
            batch = chunk_ids[start : start + 800]
            placeholders = ",".join("?" for _ in batch)
            meta_rows = conn.execute(
                "SELECT chunk_id, source_hash, chunk_index, ts, corpus, path, content, "
                f"char_start, char_end FROM source_chunks WHERE chunk_id IN ({placeholders})",
                batch,
            ).fetchall()
            for r in meta_rows:
                chunks_map[r["chunk_id"]] = r
        hits: list[tuple[SourceChunk, float]] = []
        for row in rows:
            meta = chunks_map.get(row["chunk_id"])
            if meta is not None:
                sc = max(float(-row["rank"]), 1e-6)
                hits.append((self._chunk_from_row(meta, score=sc), sc))
        return hits

    def upsert_embeddings(self, pairs: Sequence[tuple[str, Sequence[float]]]) -> int:
        """Persist vector embeddings into sqlite-vec `events_vec`."""
        if not pairs:
            return 0
        if self.read_only:
            raise RuntimeError("Cannot store embeddings in a read-only store")
        if not self._vec_loaded:
            raise RuntimeError("sqlite-vec extension is not available")
        dim = len(pairs[0][1])
        self.ensure_vec_table(dim)
        conn = self._require_conn()
        with conn:
            for event_id, vec in pairs:
                conn.execute("DELETE FROM events_vec WHERE event_id = ?", (event_id,))
                conn.execute(
                    "INSERT INTO events_vec(event_id, embedding) VALUES (?, ?)",
                    (event_id, _serialize_f32(vec)),
                )
        return len(pairs)

    def search_vector(
        self,
        query_vector: Sequence[float],
        *,
        limit: int = 20,
    ) -> list[tuple[Event, float]]:
        """Nearest-neighbor vector search over `events_vec` via sqlite-vec."""
        if not self._vec_loaded or not self._has_table("events_vec"):
            return []
        conn = self._require_conn()
        try:
            rows = conn.execute(
                "SELECT event_id, distance FROM events_vec "
                "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (_serialize_f32(query_vector), limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        if not rows:
            return []
        events_map = self.get_events_by_ids([r["event_id"] for r in rows])
        hits: list[tuple[Event, float]] = []
        for row in rows:
            ev = events_map.get(row["event_id"])
            if ev is not None:
                hits.append((ev, float(1.0 / (1.0 + max(0.0, float(row["distance"]))))))
        return hits

    def to_networkx(self) -> nx.DiGraph:
        """Export current graph into a NetworkX DiGraph for analytics and path finding."""
        return build_networkx_graph(self.list_events(), self.list_edges())

    def stats(self) -> dict[str, Any]:
        """Return database and graph summary counts without mutating read-only DBs."""
        conn = self._require_conn()
        n_events = (
            conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            if self._has_table("events")
            else 0
        )
        n_edges = (
            conn.execute("SELECT COUNT(*) FROM causal_edges").fetchone()[0]
            if self._has_table("causal_edges")
            else 0
        )
        n_docs = (
            conn.execute("SELECT COUNT(*) FROM evid_docs").fetchone()[0]
            if self._has_table("evid_docs")
            else 0
        )
        n_chunks = (
            conn.execute("SELECT COUNT(*) FROM source_chunks").fetchone()[0]
            if self._has_table("source_chunks")
            else 0
        )
        strength_rows = (
            conn.execute(
                "SELECT COALESCE(strength, 'unknown') AS s, COUNT(*) AS c "
                "FROM causal_edges GROUP BY COALESCE(strength, 'unknown')"
            ).fetchall()
            if self._has_table("causal_edges")
            else []
        )
        return {
            "db_path": str(self.db_path),
            "read_only": self.read_only,
            "events": int(n_events),
            "edges": int(n_edges),
            "evidence_docs": int(n_docs),
            "source_chunks": int(n_chunks),
            "strength_breakdown": {r["s"]: int(r["c"]) for r in strength_rows},
            "fts5_indexed": self._has_table("events_fts"),
            "chunks_fts_indexed": self._has_table("chunks_fts"),
            "vec_indexed": self._has_table("events_vec"),
            "vec_extension_loaded": self._vec_loaded,
        }


__all__ = ["ReadOnlyCorpusIndex", "SQLiteGraphStore"]
