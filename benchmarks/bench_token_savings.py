"""阶段 3 压测（一）：Prompt Token 节省率与参数敏感性基准（小语料 Overhead + 长周期曲线）。"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import tempfile
from pathlib import Path
from typing import Any

from jvs.application.engine import CausalEngine
from jvs.config import JVSSettings
from jvs.domain.models import CausalEdge, EdgeStrength, EdgeType, Event, EventType, EvidenceDoc
from jvs.domain.rules import chunk_source_text
from jvs.infrastructure.storage.corpus_index import ReadOnlyCorpusIndex

try:
    import tiktoken  # type: ignore[import-not-found]
except ImportError:
    tiktoken = None

_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")
_ASCII_WORD_RE = re.compile(r"[0-9A-Za-z_]+")

_SYNTH_TOPICS: tuple[tuple[str, str, str, str, str], ...] = (
    ("数据库连接池", "最大连接数", "20", "60", "大促压测期间连接池等待队列超时导致请求失败"),
    ("消息队列", "异步总线选型", "Kafka", "RocketMQ", "跨境专线抖动导致消费延迟飙升超过SLA"),
    ("缓存集群", "会话存储TTL", "300秒", "900秒", "高峰期缓存命中率偏低触发主库慢查询"),
    ("网关限流", "核心接口QPS阈值", "1000", "2500", "活动页流量翻倍触发误限流告警"),
    ("清结算任务", "日终对账并发度", "单线程", "16分片并行", "月末账单量激增导致对账耗时超4小时"),
    ("发版窗口", "常规上线排期", "周五晚22点", "周二上午10点", "规避周末值班人力不足的线上风险"),
    ("模型路由", "默认推理模型", "model-v1", "model-v2", "新版本吞吐翻倍且长上下文延迟下降40%"),
    ("检索索引", "召回融合策略", "仅关键词", "FTS5+向量RRF", "短词与同义表述召回率不足导致漏检"),
    ("日志归档", "冷数据保留周期", "90天", "30天", "对象存储成本持续上涨需压缩冷日志体积"),
    ("告警通道", "P1故障通知渠道", "邮件列表", "即时机器人", "夜间故障邮件响应超时超过30分钟"),
    ("权限网关", "令牌签发算法", "HS256", "RS256", "多服务共享密钥轮换风险高改用非对称验签"),
    ("定时巡检", "探活检查间隔", "60秒", "15秒", "下游依赖闪断需更早触发自动熔断切换"),
    ("配置中心", "灰度发布批次", "全量推发", "10%-50%-100%", "错误配置一次推送影响全集群可用性"),
    ("推荐召回", "向量维度配置", "1024维", "256维MRL", "内存占用过高通过截断降维压缩75%显存"),
    ("报表导出", "异步任务超时", "30秒", "180秒", "百万行财务明细导出频繁触发网关504报错"),
)


def estimate_tokens(text: str) -> tuple[int, str]:
    """计量文本 Token 数：优先 tiktoken(cl100k_base)，缺失时用确定性中英混合估算器。"""
    if not text:
        return 0, ("tiktoken:cl100k_base" if tiktoken is not None else "deterministic_cjk_ascii")
    if tiktoken is not None:
        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text)), "tiktoken:cl100k_base"

    cjk_chars = len(_CJK_RE.findall(text))
    ascii_chars = sum(len(m.group(0)) for m in _ASCII_WORD_RE.finditer(text))
    other_chars = max(0, len(text) - cjk_chars - ascii_chars)
    # 实测贴近主流中英大模型 tokenizer 密度（汉字 ~1.5 字/tok，ASCII ~4 字/tok，标点 ~2.5 字/tok）
    tokens = (
        math.ceil(cjk_chars / 1.5)
        + math.ceil(ascii_chars / 4.0)
        + math.ceil(other_chars / 2.5)
    )
    return max(1, tokens), "deterministic_cjk_ascii"


def _run_c01_overhead_check(repo_root: Path) -> dict[str, Any]:
    """在 C01（24 篇 / 6.4 KB 微语料）上实测并如实披露固定模板 Overhead。"""
    c01_dir = repo_root / "benchmarks" / "data" / "c01"
    corpus_dir = c01_dir / "corpus"
    questions_path = c01_dir / "questions.jsonl"
    events_path = c01_dir / "events.jsonl"
    edges_path = c01_dir / "edges.jsonl"
    manifest_path = c01_dir / "manifest.json"

    if not (corpus_dir.is_dir() and questions_path.is_file() and events_path.is_file()):
        return {"status": "SKIPPED", "reason": "benchmarks/data/c01 missing"}

    corpus_files = sorted(corpus_dir.glob("*.md"))
    full_corpus_text = "\n\n".join(p.read_text(encoding="utf-8") for p in corpus_files)
    corpus_bytes = len(full_corpus_text.encode("utf-8"))

    questions = [
        json.loads(ln)
        for ln in questions_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    events = [
        Event.model_validate_json(ln)
        for ln in events_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    edges = [
        CausalEdge.model_validate_json(ln)
        for ln in edges_path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    corpus_index = ReadOnlyCorpusIndex.from_directory(
        corpus_dir,
        manifest_path=manifest_path if manifest_path.is_file() else None,
        max_chunk_chars=480,
    )

    with tempfile.TemporaryDirectory(prefix="jvs_tok_c01_") as tmp_dir:
        db_path = Path(tmp_dir) / "c01_temp.db"
        with CausalEngine(
            db_path, settings=JVSSettings(db_path=db_path, privacy_enabled=False)
        ) as eng:
            eng.init()
            eng.ingest_events(events)
            eng.ingest_edges(edges, apply_gate=False)

        long_ctx_tokens: list[int] = []
        jvs_full_tokens: list[int] = []
        jvs_graph_only_tokens: list[int] = []
        estimator_name = "deterministic_cjk_ascii"

        full_settings = JVSSettings(
            db_path=db_path,
            privacy_enabled=False,
            enable_chunk_injection=True,
            chunk_top_k=3,
            chunk_max_chars=480,
        )
        graph_only_settings = JVSSettings(
            db_path=db_path,
            privacy_enabled=False,
            enable_chunk_injection=False,
            enable_chunk_retrieval=False,
        )

        with (
            CausalEngine(
                db_path, settings=full_settings, read_only=True, corpus_index=corpus_index
            ) as eng_full,
            CausalEngine(
                db_path, settings=graph_only_settings, read_only=True
            ) as eng_graph,
        ):
            for row in questions:
                q_text = row["question"]
                lc_prompt = f"以下是全部历史记录：\n{full_corpus_text}\n\n问题：{q_text}"
                lc_tok, estimator_name = estimate_tokens(lc_prompt)
                full_prep = eng_full.prepare_qa(q_text)
                graph_prep = eng_graph.prepare_qa(q_text)
                f_tok, _ = estimate_tokens(full_prep.prompt)
                g_tok, _ = estimate_tokens(graph_prep.prompt)
                long_ctx_tokens.append(lc_tok)
                jvs_full_tokens.append(f_tok)
                jvs_graph_only_tokens.append(g_tok)

    avg_lc = sum(long_ctx_tokens) / len(long_ctx_tokens)
    avg_full = sum(jvs_full_tokens) / len(jvs_full_tokens)
    avg_graph = sum(jvs_graph_only_tokens) / len(jvs_graph_only_tokens)

    return {
        "status": "PASS",
        "dataset": "benchmarks/data/c01",
        "sessions": len(corpus_files),
        "corpus_bytes": corpus_bytes,
        "questions": len(questions),
        "token_estimator": estimator_name,
        "avg_long_context_tokens": round(avg_lc, 1),
        "avg_jvs_full_tokens": round(avg_full, 1),
        "avg_jvs_graph_only_tokens": round(avg_graph, 1),
        "savings_full_pct": round((1.0 - avg_full / avg_lc) * 100.0, 2),
        "savings_graph_only_pct": round((1.0 - avg_graph / avg_lc) * 100.0, 2),
        "note": (
            "C01 语料仅 6.4 KB（24 篇短对话），图谱+切片提示词存在固定结构开销，"
            "如实披露小语料 Overhead，长周期节省效果见多会话规模曲线。"
        ),
    }


def _build_synthetic_sessions(
    db_path: Path,
    *,
    num_sessions: int,
    chunk_max_chars: int = 480,
) -> tuple[str, list[str]]:
    """构造指定会话规模的脱敏合成多会话语料库与对应因果图谱（纯临时目录）。"""
    all_docs: list[str] = []
    events: list[Event] = []
    edges: list[CausalEdge] = []
    ev_docs: list[EvidenceDoc] = []
    all_chunks = []

    n_topics = len(_SYNTH_TOPICS)
    last_event_by_topic: dict[int, str] = {}

    for s_idx in range(num_sessions):
        t_idx = s_idx % n_topics
        subj, obj, old_v, new_v, reason = _SYNTH_TOPICS[t_idx]
        cycle = s_idx // n_topics
        month = (s_idx // 25) % 10 + 1
        day = (s_idx % 25) + 1
        ts = f"2026-{month:02d}-{day:02d}"
        ver_old = f"{old_v}" if cycle == 0 else f"{new_v}-r{cycle}"
        ver_new = f"{new_v}" if cycle == 0 else f"{new_v}-r{cycle + 1}"

        doc_text = (
            f"# {ts} 工程例会与变更纪要 #{s_idx + 1:04d}（主题：{subj}）\n"
            f"背景说明：本轮会话复盘 {subj} 在生产环境的运行表现，重点检查 {obj} 配置与稳定性指标。"
            f"压测与线上监控显示，第 {cycle + 1} 阶段在高峰时段出现明显抖动与资源排队现象。\n"
            f"排查细节：开发与运维共同核对过去两周的监控曲线、慢查询日志与发布回滚记录，"
            f"确认直接触发原因为「{reason}」。同时梳理了上下游依赖的兼容性与灰度回滚预案。\n"
            f"最终决议：将 {subj} 的 {obj} 由「{ver_old}」正式调整为「{ver_new}」，"
            f"并要求在下一次全链路压测中验证 P95 延迟、错误率与资源水位均满足 SLA 要求。\n"
            f"补充备注：相关变更已同步登记至配置审计清单与值班交接文档，便于跨会话回溯追踪。"
        )
        digest = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
        all_docs.append(doc_text)
        ev_docs.append(
            EvidenceDoc(
                hash=digest,
                path=f"sessions/session_{s_idx + 1:04d}.md",
                content=doc_text,
                ingested_at=f"{ts}T10:00:00+08:00",
            )
        )
        all_chunks.extend(
            chunk_source_text(
                doc_text,
                source_hash=digest,
                corpus=f"会话{s_idx + 1:04d}",
                path=f"sessions/session_{s_idx + 1:04d}.md",
                max_chunk_chars=chunk_max_chars,
            )
        )

        # 每个会话落库 3 个结构化事件（触发背景 + 状态变更 + 压测验证），规模清晰贴近真实抽取密度
        ev_cause_id = f"S{s_idx:04d}_C"
        ev_chg_id = f"S{s_idx:04d}_E"
        ev_ver_id = f"S{s_idx:04d}_V"

        events.extend(
            [
                Event(
                    id=ev_cause_id,
                    ts=ts,
                    type=EventType.OTHER,
                    subject=subj,
                    action="发现",
                    object=f"{obj}异常",
                    after=reason,
                    confidence=0.92,
                    source_hash=digest,
                    corpus=f"会话{s_idx + 1:04d}",
                ),
                Event(
                    id=ev_chg_id,
                    ts=ts,
                    type=EventType.CHANGE,
                    subject=subj,
                    action="调整",
                    object=obj,
                    before=ver_old,
                    after=ver_new,
                    reason=reason,
                    confidence=0.95,
                    source_hash=digest,
                    corpus=f"会话{s_idx + 1:04d}",
                ),
                Event(
                    id=ev_ver_id,
                    ts=ts,
                    type=EventType.OTHER,
                    subject=subj,
                    action="登记",
                    object=f"{obj}压测验收",
                    after=f"校验{ver_new}满足SLA",
                    confidence=0.88,
                    source_hash=digest,
                    corpus=f"会话{s_idx + 1:04d}",
                ),
            ]
        )
        edges.append(
            CausalEdge(
                id=f"EC_{s_idx:04d}",
                from_event=ev_cause_id,
                to_event=ev_chg_id,
                type=EdgeType.CAUSE,
                strength=EdgeStrength.STRONG,
                rationale=reason,
                confidence=0.93,
                source_hash=digest,
            )
        )
        prev_chg = last_event_by_topic.get(t_idx)
        if prev_chg is not None:
            edges.append(
                CausalEdge(
                    id=f"ES_{s_idx:04d}",
                    from_event=prev_chg,
                    to_event=ev_chg_id,
                    type=EdgeType.SUPERSEDE,
                    strength=EdgeStrength.STRONG,
                    rationale=f"第 {cycle + 1} 轮迭代覆盖旧方案 {ver_old}",
                    confidence=0.90,
                    source_hash=digest,
                )
            )
        last_event_by_topic[t_idx] = ev_chg_id

    with CausalEngine(
        db_path, settings=JVSSettings(db_path=db_path, privacy_enabled=False)
    ) as eng:
        eng.init()
        eng.store.ingest_evidence_docs(ev_docs)
        eng.store.ingest_chunks(all_chunks)
        eng.ingest_events(events)
        eng.ingest_edges(edges, apply_gate=True)

    full_history = "\n\n".join(all_docs)
    queries = [
        f"为什么{subj}的{obj}后来做了调整？最新方案是什么？"
        for subj, obj, *_ in _SYNTH_TOPICS
    ]
    return full_history, queries


def run_benchmark(
    repo_root: Path | None = None,
    *,
    session_scales: tuple[int, ...] = (50, 200, 500),
) -> dict[str, Any]:
    """运行完整 Token 节省率基准：C01 小语料实况 + 多会话规模曲线 + 参数敏感性矩阵。"""
    root = repo_root or Path(__file__).resolve().parents[1]
    c01_result = _run_c01_overhead_check(root)

    scale_curve: list[dict[str, Any]] = []
    sensitivity: list[dict[str, Any]] = []
    estimator_name = "deterministic_cjk_ascii"

    for n_sessions in session_scales:
        with tempfile.TemporaryDirectory(prefix=f"jvs_tok_{n_sessions}_") as tmp_dir:
            db_path = Path(tmp_dir) / f"sessions_{n_sessions}.db"
            full_history, queries = _build_synthetic_sessions(db_path, num_sessions=n_sessions)
            history_bytes = len(full_history.encode("utf-8"))

            lc_tokens: list[int] = []
            jvs_tokens: list[int] = []
            graph_only_tokens: list[int] = []

            full_cfg = JVSSettings(
                db_path=db_path,
                privacy_enabled=False,
                enable_chunk_injection=True,
                chunk_top_k=3,
                chunk_max_chars=480,
            )
            graph_cfg = JVSSettings(
                db_path=db_path,
                privacy_enabled=False,
                enable_chunk_injection=False,
                enable_chunk_retrieval=False,
            )

            with (
                CausalEngine(db_path, settings=full_cfg, read_only=True) as eng_full,
                CausalEngine(db_path, settings=graph_cfg, read_only=True) as eng_graph,
            ):
                for q in queries:
                    lc_prompt = f"以下是全部历史会话记录：\n{full_history}\n\n问题：{q}"
                    lc_t, estimator_name = estimate_tokens(lc_prompt)
                    f_t, _ = estimate_tokens(eng_full.prepare_qa(q).prompt)
                    g_t, _ = estimate_tokens(eng_graph.prepare_qa(q).prompt)
                    lc_tokens.append(lc_t)
                    jvs_tokens.append(f_t)
                    graph_only_tokens.append(g_t)

                # 在 200 会话（或最大规模）上跑参数敏感性矩阵
                if n_sessions == (200 if 200 in session_scales else session_scales[-1]):
                    avg_lc_ref = sum(lc_tokens) / len(lc_tokens)
                    for top_k, max_chars in (
                        (0, 480),
                        (2, 300),
                        (3, 480),
                        (5, 480),
                        (3, 800),
                    ):
                        s_cfg = JVSSettings(
                            db_path=db_path,
                            privacy_enabled=False,
                            enable_chunk_injection=top_k > 0,
                            enable_chunk_retrieval=top_k > 0,
                            chunk_top_k=top_k,
                            chunk_max_chars=max_chars,
                        )
                        with CausalEngine(db_path, settings=s_cfg, read_only=True) as s_eng:
                            s_toks = [
                                estimate_tokens(s_eng.prepare_qa(q).prompt)[0] for q in queries
                            ]
                        avg_s = sum(s_toks) / len(s_toks)
                        sensitivity.append(
                            {
                                "sessions": n_sessions,
                                "chunk_top_k": top_k,
                                "chunk_max_chars": max_chars,
                                "avg_jvs_tokens": round(avg_s, 1),
                                "savings_pct": round((1.0 - avg_s / avg_lc_ref) * 100.0, 2),
                            }
                        )

            avg_lc = sum(lc_tokens) / len(lc_tokens)
            avg_full = sum(jvs_tokens) / len(jvs_tokens)
            avg_graph = sum(graph_only_tokens) / len(graph_only_tokens)
            scale_curve.append(
                {
                    "sessions": n_sessions,
                    "events": n_sessions * 3,
                    "corpus_bytes": history_bytes,
                    "queries": len(queries),
                    "avg_long_context_tokens": round(avg_lc, 1),
                    "avg_jvs_full_tokens": round(avg_full, 1),
                    "avg_jvs_graph_only_tokens": round(avg_graph, 1),
                    "savings_full_pct": round((1.0 - avg_full / avg_lc) * 100.0, 2),
                    "savings_graph_only_pct": round((1.0 - avg_graph / avg_lc) * 100.0, 2),
                }
            )

    return {
        "benchmark": "token_savings",
        "status": "PASS",
        "token_estimator": estimator_name,
        "tiktoken_available": tiktoken is not None,
        "c01_small_corpus": c01_result,
        "long_horizon_curve": scale_curve,
        "parameter_sensitivity": sensitivity,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="JVS Prompt Token savings benchmark")
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output path")
    args = parser.parse_args()
    result = run_benchmark()
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
