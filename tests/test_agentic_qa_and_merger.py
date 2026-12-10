"""Tests for Stage 2A (Incremental Memory Merger) and Stage 2B (Agentic Causal QA Loop)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from jvs.application.engine import CausalEngine
from jvs.cli.main import app
from jvs.config import JVSSettings
from jvs.domain.evolution import (
    classify_event_evolution,
    make_deterministic_edge_id,
    make_deterministic_event_id,
)
from jvs.domain.models import (
    AgentActionType,
    CausalEdge,
    EdgeStrength,
    EdgeType,
    Event,
    EventType,
    ExtractedEventItem,
    ExtractedEventsBatch,
    IncrementalRelation,
    QAAnswer,
    QueryRewriteBatch,
    TrustLevel,
)
from jvs.infrastructure.privacy.gate import PrivacyBlocked, PrivacyGate
from jvs.infrastructure.storage.sqlite_store import SQLiteGraphStore
from jvs.mcp.server import create_mcp_server

runner = CliRunner()


class _FakeAgenticLLM:
    """Offline mock LLM supporting both structured query rewriting and final QA answers."""

    def __init__(
        self,
        *,
        rewrites: list[str] | None = None,
        focus_subjects: list[str] | None = None,
        answer_text: str = "原因：压测超时导致切换\n结果：已切换至新集群\n证据：E2",
        extracted_items: list[ExtractedEventItem] | None = None,
    ) -> None:
        self.rewrites = rewrites or []
        self.focus_subjects = focus_subjects or []
        self.answer_text = answer_text
        self.extracted_items = extracted_items or []
        self.structured_calls: list[dict[str, Any]] = []
        self.text_calls: list[list[dict[str, str]]] = []

    @property
    def model_name(self) -> str:
        return "mock-agentic-llm"

    def complete_text(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> str:
        self.text_calls.append(messages)
        return self.answer_text

    def complete_structured(
        self,
        messages: list[dict[str, str]],
        response_model: type[Any],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> Any:
        self.structured_calls.append({"messages": messages, "model": response_model.__name__})
        if response_model is QueryRewriteBatch:
            return QueryRewriteBatch(
                rewritten_queries=list(self.rewrites),
                focus_subjects=list(self.focus_subjects),
                rationale="mock rewrite",
            )
        if response_model is ExtractedEventsBatch:
            return ExtractedEventsBatch(events=list(self.extracted_items))
        raise AssertionError(f"Unexpected structured response_model: {response_model}")


# ---------------------------------------------------------------------------
# Stage 2A: Incremental Memory Merger & Evolution Rules
# ---------------------------------------------------------------------------


def test_deterministic_ids_and_domain_evolution_classification() -> None:
    e1 = Event(
        id="",
        ts="2026-08-10",
        type=EventType.DECISION,
        subject="消息队列",
        action="选型",
        object="异步总线",
        after="Kafka",
        confidence=0.9,
    )
    e1_same = e1.model_copy(deep=True)
    e2 = Event(
        id="",
        ts="2026-08-20",
        type=EventType.CHANGE,
        subject="消息队列",
        action="切换",
        object="异步总线",
        before="Kafka",
        after="RocketMQ",
        reason="延迟抖动超标",
        confidence=0.9,
    )

    id1 = make_deterministic_event_id(e1)
    assert id1 == make_deterministic_event_id(e1_same)
    id2 = make_deterministic_event_id(e2)
    assert id1 != id2
    assert make_deterministic_edge_id(id1, id2, EdgeType.SUPERSEDE) == make_deterministic_edge_id(
        id1, id2, "supersede"
    )

    e1_id = e1.model_copy(update={"id": id1})
    e2_id = e2.model_copy(update={"id": id2})

    # Conservative default (allow_rule_strong=False): closed value chain -> weak (0.68)
    cons = classify_event_evolution([e1_id], e2_id, allow_rule_strong=False)
    assert cons.relation == IncrementalRelation.SUPERSEDE
    assert len(cons.inferred_edges) == 1
    assert cons.inferred_edges[0].strength == EdgeStrength.WEAK
    assert cons.inferred_edges[0].confidence == 0.68
    assert cons.inferred_edges[0].evidence and cons.inferred_edges[0].evidence.startswith(
        "rule_inferred:"
    )

    # Explicit allow_rule_strong=True: closed value chain -> strong (0.82)
    strong = classify_event_evolution([e1_id], e2_id, allow_rule_strong=True)
    assert strong.relation == IncrementalRelation.SUPERSEDE
    assert strong.inferred_edges[0].strength == EdgeStrength.STRONG
    assert strong.inferred_edges[0].confidence == 0.82

    # Unclosed update (no `before` bridge) -> confidence <= conf_gate (will be gated to pending)
    e3_unclosed = Event(
        id="E_UNCLOSED",
        ts="2026-08-25",
        type=EventType.CHANGE,
        subject="消息队列",
        action="调整",
        object="异步总线",
        after="Pulsar",
        confidence=0.85,
    )
    unclosed = classify_event_evolution([e1_id], e3_unclosed, conf_gate=0.6, allow_rule_strong=True)
    assert unclosed.relation == IncrementalRelation.SUPERSEDE
    assert unclosed.inferred_edges[0].confidence is not None
    assert unclosed.inferred_edges[0].confidence <= 0.6
    assert any(c.severity == "conflict" for c in unclosed.conflicts)

    # Resolve & Evolve classification
    issue_ev = Event(
        id="E_ERR",
        ts="2026-08-21",
        type=EventType.OTHER,
        subject="支付网关",
        action="发生",
        object="连接超时故障",
        confidence=0.9,
    )
    fix_ev = Event(
        id="E_FIX",
        ts="2026-08-22",
        type=EventType.BUGFIX,
        subject="支付网关",
        action="修复",
        object="连接超时故障",
        after="恢复正常",
        confidence=0.9,
    )
    res_assess = classify_event_evolution([issue_ev], fix_ev)
    assert res_assess.relation == IncrementalRelation.RESOLVE
    assert res_assess.inferred_edges[0].type == EdgeType.RESOLVE
    assert res_assess.inferred_edges[0].strength == EdgeStrength.WEAK


def test_incremental_merger_dedup_reason_enrichment_and_gate_enforcement(tmp_path: Path) -> None:
    db = tmp_path / "inc_merge.db"
    with CausalEngine(db, settings=JVSSettings(db_path=db, privacy_enabled=False)) as engine:
        engine.init()
        # Round 1: initial event without reason
        r1 = engine.ingest_incremental(
            [
                Event(
                    id="E1",
                    ts="2026-09-01",
                    type=EventType.DECISION,
                    subject="检索缓存",
                    action="设定",
                    object="TTL配置",
                    after="300秒",
                    confidence=0.9,
                )
            ]
        )
        assert r1.inserted_events == ["E1"]
        assert not r1.duplicate_events

        # Round 2: semantic duplicate on same date carrying missing `reason`
        r2 = engine.ingest_incremental(
            [
                Event(
                    id="",
                    ts="2026-09-01",
                    type=EventType.DECISION,
                    subject="检索缓存",
                    action="设定",
                    object="TTL配置",
                    after="300秒",
                    reason="避免高峰穿透主库",
                    confidence=0.9,
                )
            ]
        )
        assert r2.inserted_events == []
        assert r2.duplicate_events == ["E1"]
        assert r2.enriched_reasons == ["E1"]

        # Verify reason persisted AND FTS5 updated so searching by reason finds E1
        ev1 = engine.store.get_event("E1")
        assert ev1 is not None and ev1.reason == "避免高峰穿透主库"
        fts_hits = engine.store.search_fts("高峰穿透")
        assert any(ev.id == "E1" for ev, _ in fts_hits)

        # Round 3: duplicate with a different reason must NOT overwrite existing reason
        r3 = engine.ingest_incremental(
            [
                Event(
                    id="E1",
                    ts="2026-09-01",
                    type=EventType.DECISION,
                    subject="检索缓存",
                    action="设定",
                    object="TTL配置",
                    after="300秒",
                    reason="不应覆盖原原因",
                    confidence=0.9,
                )
            ]
        )
        assert r3.duplicate_events == ["E1"]
        assert r3.enriched_reasons == []
        assert engine.store.get_event("E1").reason == "避免高峰穿透主库"  # type: ignore[union-attr]

        # Round 4: unclosed state change (no `before`) -> edge strictly relabeled to pending by gate
        r4 = engine.ingest_incremental(
            [
                Event(
                    id="E2",
                    ts="2026-09-05",
                    type=EventType.CHANGE,
                    subject="检索缓存",
                    action="调整",
                    object="TTL配置",
                    after="600秒",
                    confidence=0.85,
                )
            ],
            allow_rule_strong=True,
        )
        assert r4.inserted_events == ["E2"]
        assert len(r4.inferred_edges) == 1
        assert r4.inferred_edges[0].strength == EdgeStrength.PENDING
        assert r4.edge_stats["relabeled_pending"] == 1
        stored_edges = engine.store.get_incident_edges("E2")
        assert len(stored_edges) == 1
        assert stored_edges[0].strength == "pending"

        # Round 5: closed value chain (`before="600秒"`) with allow_rule_strong=True -> strong
        r5 = engine.ingest_incremental(
            [
                Event(
                    id="E3",
                    ts="2026-09-10",
                    type=EventType.CHANGE,
                    subject="检索缓存",
                    action="调整",
                    object="TTL配置",
                    before="600秒",
                    after="900秒",
                    reason="命中率偏低",
                    confidence=0.92,
                )
            ],
            allow_rule_strong=True,
        )
        assert r5.inserted_events == ["E3"]
        assert len(r5.inferred_edges) == 1
        assert r5.inferred_edges[0].from_event == "E2"
        assert r5.inferred_edges[0].to_event == "E3"
        assert r5.inferred_edges[0].strength == EdgeStrength.STRONG


def test_incremental_merger_strictly_indexed_zero_list_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O(M*K) contract: merging into a large graph must NEVER call store.list_events()."""
    db = tmp_path / "large_inc.db"
    bulk_events = [
        Event(
            id=f"EB{i:04d}",
            ts=f"2026-0{(i % 8) + 1}-{(i % 27) + 1:02d}",
            type=EventType.OTHER,
            subject=f"模块{i % 50}",
            action="更新",
            object=f"配置项{i}",
            after=f"值{i}",
            confidence=0.9,
        )
        for i in range(600)
    ]
    bulk_events.append(
        Event(
            id="TARGET_OLD",
            ts="2026-08-01",
            type=EventType.DECISION,
            subject="订单路由",
            action="配置",
            object="灰度比例",
            after="10%",
            confidence=0.9,
        )
    )

    with CausalEngine(db, settings=JVSSettings(db_path=db, privacy_enabled=False)) as engine:
        engine.init()
        engine.ingest_events(bulk_events)

        def _forbid_list_events(self: SQLiteGraphStore) -> list[Event]:
            raise AssertionError("IncrementalMemoryService must not call list_events()!")

        monkeypatch.setattr(SQLiteGraphStore, "list_events", _forbid_list_events)

        res = engine.ingest_incremental(
            [
                Event(
                    id="",
                    ts="2026-08-15",
                    type=EventType.CHANGE,
                    subject="订单路由",
                    action="调整",
                    object="灰度比例",
                    before="10%",
                    after="50%",
                    reason="核心链路压测通过",
                    confidence=0.95,
                )
            ],
            allow_rule_strong=True,
        )
        assert len(res.inserted_events) == 1
        assert len(res.inferred_edges) == 1
        assert res.inferred_edges[0].from_event == "TARGET_OLD"
        assert res.inferred_edges[0].strength == EdgeStrength.STRONG
        assert res.candidate_pool_checked < 100


def test_ingest_text_incremental_dual_track(tmp_path: Path) -> None:
    db = tmp_path / "text_inc.db"
    fake_llm = _FakeAgenticLLM(
        extracted_items=[
            ExtractedEventItem(
                ts="2026-09-12",
                type=EventType.CHANGE,
                subject="网关限流",
                action="调整",
                object="QPS上限",
                before="1000",
                after="2000",
                reason="大促流量翻倍",
                confidence=0.9,
                trust_level=TrustLevel.HIGH,
            )
        ]
    )
    with CausalEngine(
        db,
        settings=JVSSettings(db_path=db, privacy_enabled=False),
        llm_client=fake_llm,
    ) as engine:
        engine.init()
        engine.ingest_events(
            [
                Event(
                    id="GW_INIT",
                    ts="2026-09-01",
                    type=EventType.DECISION,
                    subject="网关限流",
                    action="设定",
                    object="QPS上限",
                    after="1000",
                    confidence=0.9,
                )
            ]
        )
        res = engine.ingest_text_incremental(
            "# 2026-09-12 网关评审\n由于大促流量翻倍，网关限流 QPS 上限从 1000 调整为 2000。",
            corpus="评审纪要",
            path="gateway.md",
            allow_rule_strong=False,
        )
        assert len(res.inserted_events) == 1
        assert res.evidence_docs_inserted == 1
        assert res.chunks_inserted >= 1
        assert len(res.inferred_edges) == 1
        assert res.inferred_edges[0].from_event == "GW_INIT"
        assert res.inferred_edges[0].strength == EdgeStrength.WEAK


# ---------------------------------------------------------------------------
# Stage 2B: Agentic Multi-Step Causal QA Loop
# ---------------------------------------------------------------------------


def test_qa_answer_backward_compat_deserialization() -> None:
    legacy_payload = {
        "qid": "Q01",
        "question": "为什么扩容？",
        "answer_text": "原因：超时\n结果：扩容\n证据：E1",
        "evidence_chain": [],
        "anchors": ["E1"],
    }
    ans = QAAnswer.model_validate(legacy_payload)
    assert ans.agent_steps == []


def test_agentic_loop_one_step_exit_when_initial_evidence_sufficient(
    sample_graph_db: Path,
) -> None:
    """When Step 1 already finds a strong causal chain, Agentic loop exits in 1 step."""
    settings = JVSSettings(db_path=sample_graph_db, privacy_enabled=False)
    with CausalEngine(sample_graph_db, settings=settings, read_only=True) as engine:
        det_ans = engine.ask("为什么扩容连接池？", use_llm=False, agentic=False)
        assert det_ans.agent_steps == []

        ag_ans = engine.ask("为什么扩容连接池？", use_llm=False, agentic=True, max_steps=3)
        assert ag_ans.pipeline_ok is True
        assert len(ag_ans.agent_steps) == 1
        assert ag_ans.agent_steps[0].action == AgentActionType.INITIAL_SEARCH
        assert ag_ans.agent_steps[0].evidence_sufficient is True
        assert "连接池" in ag_ans.answer_text or "压测" in ag_ans.answer_text


def test_agentic_loop_rewrite_query_llm_and_privacy_gate(tmp_path: Path) -> None:
    """Step 2 LLM query rewrite recovers renamed nodes and enforces Fail-Closed PrivacyGate."""
    db = tmp_path / "agentic_rw.db"
    with CausalEngine(db, settings=JVSSettings(db_path=db, privacy_enabled=False)) as engine:
        engine.init()
        engine.ingest_events(
            [
                Event(
                    id="N_NOISE",
                    ts="2026-08-01",
                    type=EventType.OTHER,
                    subject="线上缓存讨论",
                    action="提及",
                    object="方案评估",
                    after="待定",
                    confidence=0.8,
                ),
                Event(
                    id="N_CAUSE",
                    ts="2026-08-10",
                    type=EventType.OTHER,
                    subject="Memcached集群",
                    action="出现",
                    object="内存碎片告警",
                    after="命中率骤降",
                    confidence=0.95,
                ),
                Event(
                    id="N_EFFECT",
                    ts="2026-08-11",
                    type=EventType.CHANGE,
                    subject="Memcached集群",
                    action="替换",
                    object="会话存储后端",
                    before="Memcached",
                    after="Redis Cluster",
                    reason="内存碎片导致命中率骤降",
                    confidence=0.95,
                ),
            ]
        )
        engine.ingest_edges(
            [
                CausalEdge(
                    id="C_MEM_REDIS",
                    from_event="N_CAUSE",
                    to_event="N_EFFECT",
                    type=EdgeType.CAUSE,
                    strength=EdgeStrength.STRONG,
                    rationale="Memcached 内存碎片告警导致命中率骤降，触发迁移至 Redis Cluster",
                    confidence=0.92,
                )
            ]
        )

    # 1) Mock LLM rewrites vague query to exact entity name and recovers strong chain in Step 2
    fake_llm = _FakeAgenticLLM(
        rewrites=["Memcached集群 会话存储后端 替换 Redis Cluster"],
        focus_subjects=["Memcached集群"],
        answer_text=(
            "原因：内存碎片告警导致命中率骤降\n"
            "结果：替换为 Redis Cluster\n"
            "证据：N_CAUSE -> N_EFFECT"
        ),
    )
    with CausalEngine(
        db,
        settings=JVSSettings(db_path=db, privacy_enabled=False),
        read_only=True,
        llm_client=fake_llm,
    ) as engine:
        ans = engine.ask(
            "为什么线上缓存讨论最后换了存储方案？",
            use_llm=True,
            agentic=True,
            max_steps=3,
        )
        actions = [s.action for s in ans.agent_steps]
        assert actions[0] == AgentActionType.INITIAL_SEARCH
        assert AgentActionType.REWRITE_QUERY in actions
        assert AgentActionType.VERIFY_EVIDENCE in actions
        assert AgentActionType.FALLBACK_M1_11 not in actions
        assert ans.anchors[0] == "N_EFFECT"
        assert len(fake_llm.structured_calls) == 1
        assert len(fake_llm.text_calls) == 1

    # 2) PrivacyGate Fail-Closed MUST block outbound LLM rewrite when sensitive name is present
    names_file = tmp_path / "names.json"
    names_file.write_text(
        json.dumps({"forbidden_names": ["敏感测试人"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    gate = PrivacyGate(names_path=names_file, require_names=True, enabled=True)
    with (
        CausalEngine(
            db,
            settings=JVSSettings(db_path=db, privacy_enabled=True),
            read_only=True,
            llm_client=fake_llm,
            privacy_gate=gate,
        ) as engine,
        pytest.raises(PrivacyBlocked),
    ):
        engine.ask(
            "敏感测试人为什么改了线上缓存讨论方案？",
            use_llm=True,
            agentic=True,
            max_steps=3,
        )


def test_agentic_loop_expand_timeline_across_months(tmp_path: Path) -> None:
    """Step 3 EXPAND_TIMELINE breaks the 12-day neighbor window to find a change 70 days later."""
    db = tmp_path / "agentic_tl.db"
    with CausalEngine(db, settings=JVSSettings(db_path=db, privacy_enabled=False)) as engine:
        engine.init()
        engine.ingest_events(
            [
                Event(
                    id="TL_OLD",
                    ts="2026-01-10",
                    type=EventType.SCHEDULE,
                    subject="发版窗口",
                    action="定在",
                    object="旧版排期",
                    after="周五晚22点",
                    confidence=0.9,
                ),
                Event(
                    id="TL_NEW",
                    ts="2026-03-20",
                    type=EventType.CHANGE,
                    subject="发版窗口",
                    action="改期",
                    object="新版上线节奏",
                    before="周五晚22点",
                    after="周二上午10点",
                    reason="规避周末无人值班的线上故障风险",
                    confidence=0.95,
                ),
            ]
        )
        engine.ingest_edges(
            [
                CausalEdge(
                    id="E_TL_SUP",
                    from_event="TL_OLD",
                    to_event="TL_NEW",
                    type=EdgeType.EVOLVE,
                    strength=EdgeStrength.WEAK,
                    rationale="跨季度排期演进线索",
                    confidence=0.68,
                )
            ]
        )

    # Verify Step 3 EXPAND_TIMELINE runs even when initial state resolution was disabled
    # or when multi-step exploration is forced across a 70-day gap beyond neighbor_days=12
    with CausalEngine(
        db,
        settings=JVSSettings(
            db_path=db,
            privacy_enabled=False,
            anchor_k=1,
            neighbor_days=12,
        ),
        read_only=True,
    ) as engine:
        ans = engine.ask(
            "发版窗口在周五晚22点为什么变动了？",
            use_llm=False,
            agentic=True,
            max_steps=3,
        )
        assert ans.pipeline_ok is True
        assert "周二上午10点" in ans.answer_text
        assert "周末" in ans.answer_text or "值班" in ans.answer_text
        assert len(ans.agent_steps) >= 1
        assert AgentActionType.FALLBACK_M1_11 not in [s.action for s in ans.agent_steps]

    # Explicitly exercise Step 3 EXPAND_TIMELINE: with anchor_k=1 and an older anchor whose
    # subject matches S3_A best in FTS, Step 2 retrieve(k=1) still lands on S3_A while
    # Step 3 store.timeline(subject=...) pulls the distant causal chain 100 days later.
    db2 = tmp_path / "agentic_tl_step3.db"
    with CausalEngine(db2, settings=JVSSettings(db_path=db2, privacy_enabled=False)) as engine:
        engine.init()
        engine.ingest_events(
            [
                Event(
                    id="S3_A",
                    ts="2026-01-05",
                    type=EventType.OTHER,
                    subject="清结算任务",
                    action="初始化",
                    object="清结算任务日终批处理",
                    after="单线程模式",
                    confidence=0.9,
                ),
                Event(
                    id="S3_B",
                    ts="2026-04-15",
                    type=EventType.OTHER,
                    subject="清结算任务",
                    action="触发",
                    object="对账积压告警",
                    after="耗时超过4小时",
                    confidence=0.9,
                ),
                Event(
                    id="S3_C",
                    ts="2026-04-16",
                    type=EventType.CHANGE,
                    subject="清结算任务",
                    action="重构",
                    object="并发分片执行",
                    after="16分片并行",
                    reason="对账积压耗时超4小时",
                    confidence=0.95,
                ),
            ]
        )
        engine.ingest_edges(
            [
                CausalEdge(
                    id="S3_CAUSE",
                    from_event="S3_B",
                    to_event="S3_C",
                    type=EdgeType.CAUSE,
                    strength=EdgeStrength.STRONG,
                    rationale="对账积压耗时超过4小时导致重构为16分片并行",
                    confidence=0.93,
                )
            ]
        )

    # 1) Offline mode: Step 2 anchor-based query rewrite recovers S3_C and promotes it to anchors[0]
    with CausalEngine(
        db2,
        settings=JVSSettings(
            db_path=db2,
            privacy_enabled=False,
            anchor_k=1,
            neighbor_days=12,
            enable_state_resolution=False,
        ),
        read_only=True,
    ) as engine:
        ans2_off = engine.ask(
            "日终批处理的单线程模式为什么后来变动了？",
            use_llm=False,
            agentic=True,
            max_steps=3,
        )
        actions2_off = [s.action for s in ans2_off.agent_steps]
        assert AgentActionType.REWRITE_QUERY in actions2_off
        assert AgentActionType.VERIFY_EVIDENCE in actions2_off
        assert ans2_off.anchors[0] == "S3_C"
        assert "16分片" in ans2_off.answer_text or "对账积压" in ans2_off.answer_text

    # 2) When Step 2 rewrite still misses distant nodes, Step 3 EXPAND_TIMELINE pulls full-range
    #    subject history (100 days later) and promotes S3_C into anchors[0] for final answer.
    fake_llm_step3 = _FakeAgenticLLM(
        rewrites=["单线程模式初始化记录"],
        focus_subjects=[],
        answer_text="原因：对账积压耗时超过4小时\n结果：重构为16分片并行\n证据：S3_B -> S3_C",
    )
    with CausalEngine(
        db2,
        settings=JVSSettings(
            db_path=db2,
            privacy_enabled=False,
            anchor_k=1,
            neighbor_days=12,
            enable_state_resolution=False,
        ),
        read_only=True,
        llm_client=fake_llm_step3,
    ) as engine:
        ans2_tl = engine.ask(
            "日终批处理的单线程模式为什么后来变动了？",
            use_llm=True,
            agentic=True,
            max_steps=3,
        )
        actions2_tl = [s.action for s in ans2_tl.agent_steps]
        assert actions2_tl == [
            AgentActionType.INITIAL_SEARCH,
            AgentActionType.REWRITE_QUERY,
            AgentActionType.EXPAND_TIMELINE,
            AgentActionType.VERIFY_EVIDENCE,
        ]
        assert ans2_tl.anchors[0] == "S3_C"
        assert "16分片" in ans2_tl.answer_text or "对账积压" in ans2_tl.answer_text
        # Confirm final LLM prompt actually received promoted S3_C and strong causal edge
        final_prompt = fake_llm_step3.text_calls[-1][0]["content"]
        assert "[S3_C]" in final_prompt
        assert "16分片并行" in final_prompt


def test_agentic_loop_strict_m1_11_fallback_over_budget(tmp_path: Path) -> None:
    """Exhausting step budget with no grounded or causal evidence MUST trigger M1-11 fallback."""
    db = tmp_path / "agentic_fb.db"
    with CausalEngine(db, settings=JVSSettings(db_path=db, privacy_enabled=False)) as engine:
        engine.init()
        engine.ingest_events(
            [
                Event(
                    id="ONLY_ISO",
                    ts="2026-08-05",
                    type=EventType.OTHER,
                    subject="前端样式",
                    action="记录",
                    object="按钮圆角",
                    after="4px",
                    confidence=0.9,
                )
            ]
        )

    with CausalEngine(
        db,
        settings=JVSSettings(db_path=db, privacy_enabled=False),
        read_only=True,
    ) as engine:
        # 1) Unrelated question -> exhausts all 3 exploration steps + M1-11 fallback
        ans_unrel = engine.ask(
            "量子计算集群为什么昨晚断电了？",
            use_llm=False,
            agentic=True,
            max_steps=3,
        )
        actions = [s.action for s in ans_unrel.agent_steps]
        assert actions == [
            AgentActionType.INITIAL_SEARCH,
            AgentActionType.REWRITE_QUERY,
            AgentActionType.EXPAND_TIMELINE,
            AgentActionType.FALLBACK_M1_11,
        ]
        assert "证据不足" in ans_unrel.answer_text
        assert "M1-11" in ans_unrel.answer_text or "降级" in ans_unrel.answer_text

        # 2) Isolated event with no causal chain and no reason asked "why" -> M1-11 fallback
        ans_why = engine.ask(
            "前端样式的按钮圆角为什么改成了4px？",
            use_llm=False,
            agentic=True,
            max_steps=2,
        )
        actions_why = [s.action for s in ans_why.agent_steps]
        assert actions_why == [
            AgentActionType.INITIAL_SEARCH,
            AgentActionType.REWRITE_QUERY,
            AgentActionType.FALLBACK_M1_11,
        ]
        assert "证据不足" in ans_why.answer_text
        assert ans_why.degradation is not None and ans_why.degradation.degraded is True


def test_agentic_timeline_blocks_unrelated_subject_hijack(tmp_path: Path) -> None:
    """Cross-subject guard: unrelated subject's strong chain MUST NOT hijack primary anchor."""
    db = tmp_path / "agentic_hijack.db"
    with CausalEngine(db, settings=JVSSettings(db_path=db, privacy_enabled=False)) as engine:
        engine.init()
        engine.ingest_events(
            [
                Event(
                    id="ISO_UI",
                    ts="2026-08-05",
                    type=EventType.OTHER,
                    subject="前端样式",
                    action="记录",
                    object="按钮圆角配置",
                    after="4px",
                    confidence=0.9,
                ),
                Event(
                    id="NOISE_DB",
                    ts="2026-08-06",
                    type=EventType.OTHER,
                    subject="后台连接池",
                    action="备注",
                    object="按钮圆角无关监控项",
                    after="观察中",
                    confidence=0.8,
                ),
                Event(
                    id="DB_CAUSE",
                    ts="2026-07-01",
                    type=EventType.OTHER,
                    subject="后台连接池",
                    action="触发",
                    object="压测超时告警",
                    after="排队超时",
                    confidence=0.95,
                ),
                Event(
                    id="DB_FIX",
                    ts="2026-07-02",
                    type=EventType.CHANGE,
                    subject="后台连接池",
                    action="扩容",
                    object="最大连接数",
                    before="50",
                    after="200",
                    reason="压测超时导致扩容连接池到200",
                    confidence=0.95,
                ),
            ]
        )
        engine.ingest_edges(
            [
                CausalEdge(
                    id="E_DB_STRONG",
                    from_event="DB_CAUSE",
                    to_event="DB_FIX",
                    type=EdgeType.CAUSE,
                    strength=EdgeStrength.STRONG,
                    rationale="压测超时导致连接池扩容到200",
                    confidence=0.96,
                )
            ]
        )

    with CausalEngine(
        db,
        settings=JVSSettings(db_path=db, privacy_enabled=False, anchor_k=5),
        read_only=True,
    ) as engine:
        ans = engine.ask(
            "前端样式的按钮圆角配置为什么改成了4px？",
            use_llm=False,
            agentic=True,
            max_steps=3,
        )
        assert ans.anchors[0] == "ISO_UI"
        assert "连接池" not in ans.answer_text
        assert ans.agent_steps[-1].action == AgentActionType.FALLBACK_M1_11
        assert "证据不足" in ans.answer_text


# ---------------------------------------------------------------------------
# CLI & MCP End-to-End Exposure
# ---------------------------------------------------------------------------


def test_cli_merge_and_agentic_qa(tmp_path: Path, sample_graph_db: Path) -> None:
    # 1) jvs graph merge
    db = tmp_path / "cli_merge.db"
    init_jsonl = tmp_path / "init.jsonl"
    inc_jsonl = tmp_path / "inc.jsonl"
    init_jsonl.write_text(
        Event(
            id="CM1",
            ts="2026-09-01",
            type=EventType.DECISION,
            subject="报警通道",
            action="配置",
            object="通知渠道",
            after="邮件",
            confidence=0.9,
        ).model_dump_json()
        + "\n",
        encoding="utf-8",
    )
    inc_jsonl.write_text(
        Event(
            id="CM2",
            ts="2026-09-03",
            type=EventType.CHANGE,
            subject="报警通道",
            action="切换",
            object="通知渠道",
            before="邮件",
            after="飞书机器人",
            reason="邮件响应太慢",
            confidence=0.92,
        ).model_dump_json()
        + "\n",
        encoding="utf-8",
    )

    r1 = runner.invoke(
        app, ["graph", "merge", "--db", str(db), "--events", str(init_jsonl), "--json"]
    )
    assert r1.exit_code == 0, r1.output
    r2 = runner.invoke(
        app,
        [
            "graph",
            "merge",
            "--db",
            str(db),
            "--events",
            str(inc_jsonl),
            "--allow-rule-strong",
            "--json",
        ],
    )
    assert r2.exit_code == 0, r2.output
    payload = json.loads(r2.output)
    assert payload["inserted_events"] == ["CM2"]
    assert len(payload["inferred_edges"]) == 1
    assert payload["inferred_edges"][0]["strength"] == "strong"

    # 2) jvs qa ask --offline --agentic --json
    r3 = runner.invoke(
        app,
        [
            "qa",
            "ask",
            "为什么扩容连接池？",
            "--db",
            str(sample_graph_db),
            "--offline",
            "--agentic",
            "--max-steps",
            "3",
            "--json",
        ],
    )
    assert r3.exit_code == 0, r3.output
    ask_payload = json.loads(r3.output)
    assert len(ask_payload["agent_steps"]) == 1
    assert ask_payload["agent_steps"][0]["action"] == "initial_search"

    # 3) jvs qa run --offline --agentic
    q_file = tmp_path / "qs.jsonl"
    q_file.write_text(
        json.dumps({"qid": "QA1", "question": "为什么扩容连接池？"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "batch_out"
    r4 = runner.invoke(
        app,
        [
            "qa",
            "run",
            "--db",
            str(sample_graph_db),
            "--questions",
            str(q_file),
            "--out",
            str(out_dir),
            "--offline",
            "--agentic",
            "--max-steps",
            "3",
            "--json",
        ],
    )
    assert r4.exit_code == 0, r4.output
    meta = json.loads(r4.output)
    assert meta["provider"]["agentic"] is True
    assert meta["provider"]["mode"] == "agentic-offline"
    saved_ans = QAAnswer.model_validate_json(
        (out_dir / "answers.jsonl").read_text(encoding="utf-8").strip()
    )
    assert len(saved_ans.agent_steps) == 1


def test_mcp_incremental_and_agentic_tools(tmp_path: Path, sample_graph_db: Path) -> None:
    # 1) Read-only MCP server supports agentic causal_ask & rejects incremental write
    ro_server = create_mcp_server(
        sample_graph_db,
        settings=JVSSettings(db_path=sample_graph_db, privacy_enabled=False),
        read_only=True,
    )

    async def _exercise_ro() -> None:
        tools = await ro_server.list_tools()
        names = {t.name for t in tools}
        assert "causal_ingest_incremental" in names
        assert "causal_ask" in names

        ask_res = await ro_server.call_tool(
            "causal_ask",
            {"question": "为什么扩容连接池？", "use_llm": False, "agentic": True, "max_steps": 3},
        )
        ask_payload = json.loads(ask_res.content[0].text)
        assert ask_payload["pipeline_ok"] is True
        assert len(ask_payload["agent_steps"]) == 1

        ro_inc = await ro_server.call_tool(
            "causal_ingest_incremental",
            {"subject": "S", "action": "改", "object_name": "O"},
        )
        assert json.loads(ro_inc.content[0].text)["ok"] is False

    asyncio.run(_exercise_ro())

    # 2) Writable MCP server defaults to conservative `allow_rule_strong=False`
    w_db = tmp_path / "mcp_inc.db"
    w_server = create_mcp_server(
        w_db,
        settings=JVSSettings(db_path=w_db, privacy_enabled=False),
        read_only=False,
    )

    async def _exercise_w() -> None:
        r1 = await w_server.call_tool(
            "causal_ingest_incremental",
            {
                "event_id": "M1",
                "ts": "2026-09-01",
                "subject": "模型路由",
                "action": "设定",
                "object_name": "默认模型",
                "after": "model-a",
                "confidence": 0.9,
            },
        )
        p1 = json.loads(r1.content[0].text)
        assert p1["ok"] is True
        assert p1["result"]["inserted_events"] == ["M1"]

        r2 = await w_server.call_tool(
            "causal_ingest_incremental",
            {
                "ts": "2026-09-05",
                "subject": "模型路由",
                "action": "切换",
                "object_name": "默认模型",
                "before": "model-a",
                "after": "model-b",
                "reason": "吞吐提升两倍",
                "confidence": 0.95,
            },
        )
        p2 = json.loads(r2.content[0].text)
        assert p2["ok"] is True
        assert len(p2["result"]["inserted_events"]) == 1
        assert len(p2["result"]["inferred_edges"]) == 1
        # Conservative default prevents external MCP agent from unilaterally writing `strong`
        assert p2["result"]["inferred_edges"][0]["strength"] == "weak"

    asyncio.run(_exercise_w())
