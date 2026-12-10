"""阶段 3 压测（二）：1k / 10k 规模 FTS5 + sqlite-vec RRF 检索与 3-hop 双态 BFS 延迟压测。

硬性 FAIL 阻塞门槛（10,000 事件规模）：
- Hybrid RRF 混合检索 P95 < 50.0 ms（且 0 次 list_events() 全表扫描）
- 3-hop 双态双向 BFS 遍历 P95 < 10.0 ms
临时 SQLite 数据库严格位于系统临时目录，绝不写入或污染仓库工作树。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from jvs.config import JVSSettings
from jvs.domain.models import CausalEdge, EdgeStrength, EdgeType, Event, EventType, TraversalConfig
from jvs.domain.rules import chunk_source_text
from jvs.domain.traversal import trace_causal_chain
from jvs.infrastructure.retrieval.hybrid import HybridRetriever
from jvs.infrastructure.storage.sqlite_store import SQLiteGraphStore

HARD_LIMIT_10K_RRF_P95_MS = 50.0
HARD_LIMIT_10K_BFS_P95_MS = 10.0

_DOMAIN_TEMPLATES: tuple[tuple[str, str, str, str], ...] = (
    ("数据库连接池", "最大连接数", "压测排队超时", "扩容至60"),
    ("消息队列集群", "异步总线组件", "跨境延迟抖动", "切换RocketMQ"),
    ("缓存网关层", "会话TTL策略", "命中率偏低", "延长至900秒"),
    ("清结算批处理", "日终并发分片", "对账积压超4小时", "重构16分片"),
    ("模型推理路由", "默认服务版本", "吞吐瓶颈告警", "升级至v2"),
    ("配置中心推送", "灰度发布批次", "全量故障波及", "改三段灰度"),
    ("权限验签服务", "令牌加密算法", "共享密钥风险", "切RS256"),
    ("日志冷备归档", "对象存储周期", "成本月增超标", "压缩至30天"),
    ("告警通知通道", "P1故障触达方式", "夜间响应超时", "切即时机器人"),
    ("发版时间窗口", "常规上线排期", "周末无人值班", "改周二上午"),
)


class DeterministicHashEmbedder:
    """100% 离线确定性轻量 64 维字符 2-gram 哈希向量化器，用于真实压测 sqlite-vec KNN。"""

    def __init__(self, dim: int = 64) -> None:
        self.dim = dim

    def _encode_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        cleaned = (text or "").strip().casefold()
        if not cleaned:
            vec[0] = 1.0
            return vec
        step_grams = (
            [cleaned[i : i + 2] for i in range(len(cleaned) - 1)]
            if len(cleaned) >= 2
            else [cleaned]
        )
        for gram in step_grams:
            h = hashlib.blake2b(gram.encode("utf-8"), digest_size=4).digest()
            idx = int.from_bytes(h[:2], "little") % self.dim
            sign = 1.0 if (h[2] & 1) == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._encode_one(t) for t in texts]


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = min(len(sorted_vals) - 1, int(math.ceil(rank)))
    frac = rank - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def _summarize_latencies(samples_ms: Sequence[float]) -> dict[str, float]:
    vals = sorted(float(x) for x in samples_ms)
    mean_ms = statistics.fmean(vals) if vals else 0.0
    qps = (1000.0 / mean_ms) if mean_ms > 0 else 0.0
    return {
        "samples": len(vals),
        "mean_ms": round(mean_ms, 3),
        "p50_ms": round(_percentile(vals, 50.0), 3),
        "p95_ms": round(_percentile(vals, 95.0), 3),
        "p99_ms": round(_percentile(vals, 99.0), 3),
        "max_ms": round(vals[-1], 3) if vals else 0.0,
        "qps": round(qps, 1),
    }


def _populate_scale_db(
    db_path: Path,
    *,
    num_events: int,
    embedder: DeterministicHashEmbedder,
    vec_dim: int = 64,
) -> tuple[bool, float, list[str], list[str]]:
    """构造指定规模合成因果图谱（每 4 节点成 3-hop 强链 + 1 弱边线索 + 切片 + 可选向量）。"""
    t0 = time.perf_counter()
    events: list[Event] = []
    edges: list[CausalEdge] = []
    chunks = []
    bfs_start_ids: list[str] = []
    queries: list[str] = []

    n_tpl = len(_DOMAIN_TEMPLATES)
    group_count = num_events // 4
    remainder = num_events % 4

    for g in range(group_count):
        subj_base, obj_base, cause_txt, effect_txt = _DOMAIN_TEMPLATES[g % n_tpl]
        shard = f"S{g:04d}"
        subj = f"{subj_base}{shard}"
        month = (g % 10) + 1
        day = (g % 24) + 1
        ts0 = f"2026-{month:02d}-{day:02d}"
        ts1 = f"2026-{month:02d}-{min(day + 1, 28):02d}"
        ts2 = f"2026-{month:02d}-{min(day + 2, 28):02d}"
        ts3 = f"2026-{month:02d}-{min(day + 3, 28):02d}"

        doc_text = (
            f"# {ts2} {subj} 变更复盘\n"
            f"在分片 {shard} 上，{subj} 因 {cause_txt}，将 {obj_base} {effect_txt}。"
        )
        sh = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
        # 控制切片数为事件数的 1/4（每链 1 篇源文档），贴近真实多事件共享一篇会话文档
        chunks.extend(
            chunk_source_text(
                doc_text,
                source_hash=sh,
                corpus=f"群聊{g % 20}",
                path=f"synth/{shard}.md",
                max_chunk_chars=480,
            )
        )

        ids = [f"E{g * 4 + k:05d}" for k in range(4)]
        events.extend(
            [
                Event(
                    id=ids[0],
                    ts=ts0,
                    type=EventType.OTHER,
                    subject=subj,
                    action="监控告警",
                    object=obj_base,
                    after=cause_txt,
                    confidence=0.90,
                    source_hash=sh,
                    corpus=f"群聊{g % 20}",
                ),
                Event(
                    id=ids[1],
                    ts=ts1,
                    type=EventType.DECISION,
                    subject=subj,
                    action="评审决定",
                    object=obj_base,
                    before="旧配置",
                    after=f"预案-{shard}",
                    reason=cause_txt,
                    confidence=0.92,
                    source_hash=sh,
                    corpus=f"群聊{g % 20}",
                ),
                Event(
                    id=ids[2],
                    ts=ts2,
                    type=EventType.CHANGE,
                    subject=subj,
                    action="上线变更",
                    object=obj_base,
                    before=f"预案-{shard}",
                    after=effect_txt,
                    reason=cause_txt,
                    confidence=0.95,
                    source_hash=sh,
                    corpus=f"群聊{g % 20}",
                ),
                Event(
                    id=ids[3],
                    ts=ts3,
                    type=EventType.OTHER,
                    subject=subj,
                    action="压测验证",
                    object=f"{obj_base}验收",
                    after=f"{effect_txt}稳定通过",
                    confidence=0.91,
                    source_hash=sh,
                    corpus=f"群聊{g % 20}",
                ),
            ]
        )
        edges.extend(
            [
                CausalEdge(
                    id=f"C{g:05d}_1",
                    from_event=ids[0],
                    to_event=ids[1],
                    type=EdgeType.CAUSE,
                    strength=EdgeStrength.STRONG,
                    rationale=cause_txt,
                    confidence=0.92,
                    source_hash=sh,
                ),
                CausalEdge(
                    id=f"C{g:05d}_2",
                    from_event=ids[1],
                    to_event=ids[2],
                    type=EdgeType.SUPERSEDE,
                    strength=EdgeStrength.STRONG,
                    rationale="灰度方案升级为正式变更",
                    confidence=0.91,
                    source_hash=sh,
                ),
                CausalEdge(
                    id=f"C{g:05d}_3",
                    from_event=ids[2],
                    to_event=ids[3],
                    type=EdgeType.TRIGGER,
                    strength=EdgeStrength.STRONG,
                    rationale="变更上线触发回归压测",
                    confidence=0.89,
                    source_hash=sh,
                ),
                CausalEdge(
                    id=f"W{g:05d}_1",
                    from_event=ids[0],
                    to_event=ids[3],
                    type=EdgeType.EVOLVE,
                    strength=EdgeStrength.WEAK,
                    rationale="首尾弱关联线索",
                    confidence=0.68,
                    source_hash=sh,
                ),
            ]
        )
        bfs_start_ids.append(ids[2])
        if g < 200 or g % max(1, group_count // 100) == 0:
            queries.append(f"为什么{subj}的{obj_base}要{effect_txt}？")

    for r in range(remainder):
        idx = group_count * 4 + r
        events.append(
            Event(
                id=f"E{idx:05d}",
                ts="2026-09-01",
                type=EventType.OTHER,
                subject=f"独立模块{r}",
                action="记录",
                object="运行状态",
                after="正常",
                confidence=0.9,
            )
        )

    vec_enabled = False
    with SQLiteGraphStore(db_path, read_only=False) as store:
        store.init_db()
        store.ingest_events(events)
        store.ingest_edges(edges, apply_gate=True)
        store.ingest_chunks(chunks)
        if store._vec_loaded:
            store.ensure_vec_table(vec_dim)
            vec_pairs = [
                (ev.id, embedder._encode_one(ev.search_text())) for ev in events
            ]
            store.upsert_embeddings(vec_pairs)
            vec_enabled = True

    build_sec = round(time.perf_counter() - t0, 3)
    return vec_enabled, build_sec, queries, bfs_start_ids


def _benchmark_single_scale(
    *,
    num_events: int,
    warmup: int,
    iterations: int,
) -> dict[str, Any]:
    embedder = DeterministicHashEmbedder(dim=64)
    with tempfile.TemporaryDirectory(prefix=f"jvs_lat_{num_events}_") as tmp_dir:
        db_path = Path(tmp_dir) / f"scale_{num_events}.db"
        vec_enabled, build_sec, queries, bfs_starts = _populate_scale_db(
            db_path, num_events=num_events, embedder=embedder, vec_dim=64
        )
        db_size_mb = round(db_path.stat().st_size / (1024 * 1024), 2)

        settings = JVSSettings(
            db_path=db_path,
            privacy_enabled=False,
            lexical_full_scan_limit=500,
        )
        tcfg = TraversalConfig(
            max_hops=3,
            conf_gate=settings.conf_gate,
            allow_weak_expand=False,
            reverse_enabled=True,
            allowed_reverse_types=settings.effective_qa_reverse_types,
        )

        with SQLiteGraphStore(db_path, read_only=True) as store:
            list_events_calls = 0
            orig_list_events = store.list_events

            def _counting_list_events() -> list[Event]:
                nonlocal list_events_calls
                list_events_calls += 1
                return orig_list_events()

            store.list_events = _counting_list_events  # type: ignore[method-assign]
            retriever = HybridRetriever(
                store,
                embedding_client=embedder if vec_enabled else None,
                settings=settings,
            )

            query_vecs = [embedder._encode_one(q) for q in queries]
            n_q = len(queries)
            n_bfs = len(bfs_starts)

            # 预热 SQLite page cache 与 FTS/vec 扩展状态
            for i in range(warmup):
                q = queries[i % n_q]
                store.search_fts(q, limit=20, max_terms=settings.fts_max_terms)
                if vec_enabled:
                    store.search_vector(query_vecs[i % n_q], limit=20)
                retriever.retrieve(q, k=5)
                trace_causal_chain(
                    bfs_starts[i % n_bfs], store.get_event, store.get_incident_edges, tcfg
                )

            # 1) FTS5 trigram BM25
            fts_samples: list[float] = []
            for i in range(iterations):
                q = queries[i % n_q]
                t0 = time.perf_counter()
                store.search_fts(q, limit=20, max_terms=settings.fts_max_terms)
                fts_samples.append((time.perf_counter() - t0) * 1000.0)

            # 2) sqlite-vec KNN（未安装时严格标 SKIPPED）
            vec_section: dict[str, Any]
            if vec_enabled:
                vec_samples: list[float] = []
                for i in range(iterations):
                    qv = query_vecs[i % n_q]
                    t0 = time.perf_counter()
                    store.search_vector(qv, limit=20)
                    vec_samples.append((time.perf_counter() - t0) * 1000.0)
                vec_section = {
                    "status": "PASS",
                    "dimensions": 64,
                    **_summarize_latencies(vec_samples),
                }
            else:
                vec_section = {
                    "status": "SKIPPED",
                    "reason": "sqlite-vec extension not available in current environment",
                }

            # 3) 四路 Hybrid RRF 混合检索（含 0 次 list_events() 校验）
            list_events_calls = 0
            rrf_samples: list[float] = []
            for i in range(iterations):
                q = queries[i % n_q]
                t0 = time.perf_counter()
                hits = retriever.retrieve(q, k=5)
                rrf_samples.append((time.perf_counter() - t0) * 1000.0)
                if not hits:
                    raise RuntimeError(f"Empty RRF retrieval for query: {q}")
            rrf_stats = _summarize_latencies(rrf_samples)

            # 4) 3-hop 双态双向 BFS
            bfs_samples: list[float] = []
            for i in range(iterations):
                eid = bfs_starts[i % n_bfs]
                t0 = time.perf_counter()
                tr = trace_causal_chain(eid, store.get_event, store.get_incident_edges, tcfg)
                bfs_samples.append((time.perf_counter() - t0) * 1000.0)
                if not tr.ok or not tr.edges:
                    raise RuntimeError(f"Unexpected empty BFS traversal for {eid}")
            bfs_stats = _summarize_latencies(bfs_samples)

        rrf_status = "PASS"
        bfs_status = "PASS"
        if num_events >= 10000:
            if rrf_stats["p95_ms"] >= HARD_LIMIT_10K_RRF_P95_MS or list_events_calls > 0:
                rrf_status = "FAIL"
            if bfs_stats["p95_ms"] >= HARD_LIMIT_10K_BFS_P95_MS:
                bfs_status = "FAIL"

        return {
            "events": num_events,
            "edges": num_events,
            "db_size_mb": db_size_mb,
            "build_seconds": build_sec,
            "vec_extension_loaded": vec_enabled,
            "list_events_calls_during_rrf": list_events_calls,
            "fts5_trigram": {"status": "PASS", **_summarize_latencies(fts_samples)},
            "sqlite_vec_knn": vec_section,
            "hybrid_rrf": {
                "status": rrf_status,
                "hard_limit_p95_ms": HARD_LIMIT_10K_RRF_P95_MS if num_events >= 10000 else None,
                **rrf_stats,
            },
            "two_state_bfs_3hop": {
                "status": bfs_status,
                "hard_limit_p95_ms": HARD_LIMIT_10K_BFS_P95_MS if num_events >= 10000 else None,
                **bfs_stats,
            },
        }


def run_benchmark(
    *,
    scales: tuple[int, ...] = (1000, 10000),
    warmup: int = 20,
    iterations: int = 200,
) -> dict[str, Any]:
    """运行 1k / 10k 规模延迟压测并按硬性 P95 门槛裁决 PASS/FAIL。"""
    results: dict[str, Any] = {}
    overall_status = "PASS"
    vec_status = "SKIPPED"

    for n_events in scales:
        sec = _benchmark_single_scale(
            num_events=n_events,
            warmup=warmup,
            iterations=iterations,
        )
        results[f"{n_events}_events"] = sec
        if sec["sqlite_vec_knn"]["status"] == "PASS":
            vec_status = "PASS"
        if (
            sec["hybrid_rrf"]["status"] == "FAIL"
            or sec["two_state_bfs_3hop"]["status"] == "FAIL"
        ):
            overall_status = "FAIL"

    return {
        "benchmark": "scale_latency",
        "status": overall_status,
        "vector_subtest_status": vec_status,
        "hard_thresholds_10k": {
            "hybrid_rrf_p95_ms_lt": HARD_LIMIT_10K_RRF_P95_MS,
            "two_state_bfs_3hop_p95_ms_lt": HARD_LIMIT_10K_BFS_P95_MS,
            "list_events_calls_eq": 0,
        },
        "scales": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="JVS 1k/10k scale retrieval & BFS latency benchmark"
    )
    parser.add_argument("--iterations", type=int, default=200)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    result = run_benchmark(warmup=args.warmup, iterations=args.iterations)
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
