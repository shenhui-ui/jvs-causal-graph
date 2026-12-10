"""阶段 1C + 1D 单元测试：7 场景时序消歧真值表、M1-11 降级守卫、零标签泄漏意图路由与离线消费。"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest

from jvs.application.engine import CausalEngine
from jvs.application.evaluation import RuleEvaluator
from jvs.application.qa import QAService, _offline_extractive_answer
from jvs.config import JVSSettings
from jvs.domain.models import (
    CausalEdge,
    DegradationClass,
    Event,
    GoldAnswer,
    Question,
    QuestionIntent,
    SourceChunk,
    StateStatus,
    TraversalConfig,
    TraversalResult,
    TraversedEdge,
)
from jvs.domain.rules import (
    assess_degradation,
    assess_qa_degradation,
    has_valid_causal_evidence,
    infer_question_intent,
    is_valid_causal_edge,
    load_fallback_policy,
    resolve_temporal_states,
)
from jvs.infrastructure.retrieval.hybrid import HybridRetriever
from jvs.infrastructure.storage.corpus_index import ReadOnlyCorpusIndex
from jvs.infrastructure.storage.sqlite_store import SQLiteGraphStore

# ---------------------------------------------------------------------------
# 1. 配置开关、默认 qa_reverse_types 与领域纯分层守卫
# ---------------------------------------------------------------------------


def test_settings_1c_1d_defaults_and_safe_summary():
    cfg = JVSSettings()
    assert cfg.qa_reverse_types == ("cause", "trigger", "supersede")
    assert "evolve" not in cfg.qa_reverse_types
    assert cfg.enable_state_resolution is True
    assert cfg.enable_intent_routing is True

    summary = cfg.safe_summary()
    assert summary["qa_reverse_types"] == ["cause", "trigger", "supersede"]
    assert summary["enable_state_resolution"] is True
    assert summary["enable_intent_routing"] is True

    # v201_compat=True 时，QAService 与 safe_summary() 均须如实冻结旧版行为
    compat_cfg = JVSSettings(v201_compat=True)
    compat_summary = compat_cfg.safe_summary()
    assert compat_cfg.effective_qa_reverse_types == ("cause", "trigger")
    assert compat_summary["qa_reverse_types"] == ["cause", "trigger"]
    assert compat_summary["enable_state_resolution"] is False
    assert compat_summary["enable_intent_routing"] is False
    assert compat_summary["enable_chunk_injection"] is False
    assert compat_summary["enable_chunk_retrieval"] is False
    with SQLiteGraphStore(":memory:") as store:
        store.init_db()
        svc = QAService(store, HybridRetriever(store, settings=compat_cfg), settings=compat_cfg)
        assert svc._traversal_config().allowed_reverse_types == ("cause", "trigger")


def test_domain_layer_remains_pure_no_sqlite_http_or_env():
    """验证 src/jvs/domain/ 严格遵守单向分层：零 SQLite、零 HTTP、零 os.environ。"""
    domain_dir = Path(__file__).resolve().parents[1] / "src" / "jvs" / "domain"
    forbidden_modules = {"sqlite3", "httpx", "requests", "urllib", "openai", "os"}
    for py_file in sorted(domain_dir.glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    assert root_mod not in forbidden_modules, f"{py_file.name} 导入了 {root_mod}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_mod = node.module.split(".")[0]
                assert root_mod not in forbidden_modules, f"{py_file.name} 导入了 {root_mod}"
        assert "os.environ" not in src


# ---------------------------------------------------------------------------
# 2. 《时序覆盖消歧决策真值表》7 场景表驱动单测 (T1 - T7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "events", "edges", "kwargs", "expected"),
    [
        # T1：显式 strong supersede 边（最高优先级 P1），传递链 E1 -> E2 -> E3
        (
            "T1_explicit_strong_supersede_chain",
            [
                Event(
                    id="E1",
                    ts="2026-05-01",
                    subject="鉴权",
                    action="定",
                    object="算法",
                    after="HS256",
                ),
                Event(
                    id="E2",
                    ts="2026-06-01",
                    subject="鉴权",
                    action="改",
                    object="算法",
                    after="RS256",
                ),
                Event(
                    id="E3",
                    ts="2026-07-01",
                    subject="鉴权",
                    action="改",
                    object="算法",
                    after="ES256",
                ),
            ],
            [
                CausalEdge(
                    id="A1",
                    from_event="E1",
                    to_event="E2",
                    type="supersede",
                    strength="strong",
                    confidence=0.9,
                ),
                CausalEdge(
                    id="A2",
                    from_event="E2",
                    to_event="E3",
                    type="supersede",
                    strength="strong",
                    confidence=0.92,
                ),
            ],
            {},
            {
                "E1": (StateStatus.SUPERSEDED, "2026-05-01", "E3", [], "explicit_edge"),
                "E2": (StateStatus.SUPERSEDED, "2026-06-01", "E3", ["E1"], "explicit_edge"),
                "E3": (StateStatus.ACTIVE, "2026-07-01", None, ["E1", "E2"], "explicit_edge"),
            },
        ),
        # T2：隐式值域闭环（次优先级 P2），仅存在 weak 边或无边但 E1.after ≈ E2.before
        (
            "T2_implicit_value_chain_without_strong_edge",
            [
                Event(
                    id="E1",
                    ts="2026-05-10",
                    subject="网关",
                    action="设定",
                    object="超时",
                    after="300ms",
                ),
                Event(
                    id="E2",
                    ts="2026-06-12",
                    subject="网关",
                    action="调整",
                    object="接口超时",
                    before="300ms",
                    after="500ms",
                ),
            ],
            [
                CausalEdge(
                    id="A_WEAK",
                    from_event="E1",
                    to_event="E2",
                    type="evolve",
                    strength="weak",
                    confidence=0.7,
                ),
            ],
            {},
            {
                "E1": (StateStatus.SUPERSEDED, "2026-05-10", "E2", [], "value_chain"),
                "E2": (StateStatus.ACTIVE, "2026-06-12", None, ["E1"], "value_chain"),
            },
        ),
        # T3：发言日 source_ts 优先于日程日 event.ts，并纠偏因日程日倒置画反的 supersede 边
        (
            "T3_source_ts_overrides_schedule_ts_and_fixes_inverted_edge",
            [
                Event(
                    id="E_OLD",
                    ts="2026-08-28",
                    type="schedule",
                    subject="本周例会",
                    action="定在",
                    object="会议时间",
                    after="周五下午3点",
                    source_hash="hash_0824",
                ),
                Event(
                    id="E_NEW",
                    ts="2026-08-27",
                    type="schedule",
                    subject="例会",
                    action="改期",
                    object="例会时间",
                    after="周五上午10点",
                    source_hash="hash_0825",
                ),
            ],
            [
                # 模拟缺陷图谱按日程日 08-27 < 08-28 画反的边
                CausalEdge(
                    id="A_INV",
                    from_event="E_NEW",
                    to_event="E_OLD",
                    type="supersede",
                    strength="strong",
                    confidence=0.85,
                ),
            ],
            {"source_ts_map": {"hash_0824": "2026-08-24", "hash_0825": "2026-08-25"}},
            {
                "E_OLD": (StateStatus.SUPERSEDED, "2026-08-24", "E_NEW", [], "temporal_override"),
                "E_NEW": (StateStatus.ACTIVE, "2026-08-25", None, ["E_OLD"], "temporal_override"),
            },
        ),
        # T4a：ts == "unknown" 无 source_ts/文本日期/闭环时，不得覆盖已知日期事件，标 PARALLEL_REF
        (
            "T4a_unknown_ts_cannot_override_dated_without_closure",
            [
                Event(
                    id="E_DATED",
                    ts="2026-08-20",
                    subject="限流",
                    action="设定",
                    object="QPS",
                    after="1000",
                ),
                Event(
                    id="E_UNK",
                    ts="unknown",
                    subject="限流",
                    action="讨论",
                    object="QPS",
                    after="2000",
                ),
            ],
            [],
            {},
            {
                "E_DATED": (StateStatus.ACTIVE, "2026-08-20", None, [], "standalone"),
                "E_UNK": (StateStatus.PARALLEL_REF, "unknown", None, [], "unknown_ref"),
            },
        ),
        # T4b：ts == "unknown" 经由 T2 值域闭环允许覆盖已知日期事件
        (
            "T4b_unknown_ts_allowed_via_value_chain",
            [
                Event(
                    id="E_DATED",
                    ts="2026-08-20",
                    subject="限流",
                    action="设定",
                    object="QPS",
                    after="1000",
                ),
                Event(
                    id="E_UNK",
                    ts="unknown",
                    subject="限流",
                    action="改为",
                    object="QPS",
                    before="1000",
                    after="2000",
                ),
            ],
            [],
            {},
            {
                "E_DATED": (StateStatus.SUPERSEDED, "2026-08-20", "E_UNK", [], "value_chain"),
                "E_UNK": (StateStatus.ACTIVE, "unknown", None, ["E_DATED"], "value_chain"),
            },
        ),
        # T5：相对月日无年份，使用参数化 default_year=2025（严禁硬编码 2026）
        (
            "T5_relative_month_day_uses_parameterized_default_year",
            [
                Event(
                    id="E1",
                    ts="8月20日",
                    subject="演练",
                    action="安排",
                    object="时间",
                    after="8月25日",
                ),
                Event(
                    id="E2",
                    ts="8月29日",
                    subject="演练",
                    action="改期",
                    object="时间",
                    after="9月2日",
                ),
            ],
            [],
            {"default_year": 2025},
            {
                "E1": (StateStatus.SUPERSEDED, "2025-08-20", "E2", [], "temporal_override"),
                "E2": (StateStatus.ACTIVE, "2025-08-29", None, ["E1"], "temporal_override"),
            },
        ),
        # T6：同日并发覆盖，按 (effective_ts, chunk_index, char_start, event_id) 确定性序裁决
        (
            "T6_same_day_concurrent_override_by_chunk_order",
            [
                Event(
                    id="E_AM",
                    ts="2026-08-26",
                    subject="灰度发布",
                    action="安排",
                    object="计划",
                    after="下午2点上线",
                    source_hash="same_doc_hash",
                ),
                Event(
                    id="E_PM",
                    ts="2026-08-26",
                    subject="灰度发布",
                    action="取消",
                    object="计划",
                    after="因压测告警暂停上线",
                    source_hash="same_doc_hash",
                ),
            ],
            [],
            {"chunk_order_map": {"E_AM": (0, 12), "E_PM": (1, 180)}},
            {
                "E_AM": (StateStatus.SUPERSEDED, "2026-08-26", "E_PM", [], "same_day_order"),
                "E_PM": (StateStatus.ACTIVE, "2026-08-26", None, ["E_AM"], "same_day_order"),
            },
        ),
        # T7a：同日不同源等权互斥且无 before 承接 -> CONFLICT_UNRESOLVED
        (
            "T7a_same_day_equal_weight_conflict_different_sources",
            [
                Event(
                    id="E_A",
                    ts="2026-08-26",
                    type="decision",
                    subject="缓存策略",
                    action="定为",
                    object="TTL",
                    after="60s",
                    source_hash="src_hash_alpha",
                ),
                Event(
                    id="E_B",
                    ts="2026-08-26",
                    type="decision",
                    subject="缓存策略",
                    action="定为",
                    object="TTL",
                    after="300s",
                    source_hash="src_hash_beta",
                ),
            ],
            [],
            {},
            {
                "E_A": (StateStatus.CONFLICT_UNRESOLVED, "2026-08-26", None, [], "conflict"),
                "E_B": (StateStatus.CONFLICT_UNRESOLVED, "2026-08-26", None, [], "conflict"),
            },
        ),
        # T7b：显式环路冲突 -> CONFLICT_UNRESOLVED（无死循环、不强判单胜者）
        (
            "T7b_explicit_cycle_conflict",
            [
                Event(
                    id="E_X", ts="2026-08-26", subject="路由", action="切", object="模式", after="A"
                ),
                Event(
                    id="E_Y", ts="2026-08-26", subject="路由", action="切", object="模式", after="B"
                ),
            ],
            [
                CausalEdge(
                    id="CYC1",
                    from_event="E_X",
                    to_event="E_Y",
                    type="supersede",
                    strength="strong",
                    confidence=0.9,
                ),
                CausalEdge(
                    id="CYC2",
                    from_event="E_Y",
                    to_event="E_X",
                    type="supersede",
                    strength="strong",
                    confidence=0.9,
                ),
            ],
            {},
            {
                "E_X": (StateStatus.CONFLICT_UNRESOLVED, "2026-08-26", None, [], "conflict"),
                "E_Y": (StateStatus.CONFLICT_UNRESOLVED, "2026-08-26", None, [], "conflict"),
            },
        ),
    ],
)
def test_temporal_state_resolution_truth_table(scenario, events, edges, kwargs, expected):
    resolutions = resolve_temporal_states(events, edges, **kwargs)
    by_id = {r.event_id: r for r in resolutions}
    assert set(by_id.keys()) == set(expected.keys()), f"{scenario} missing event ids"
    for eid, (exp_status, exp_ts, exp_by, exp_sup, exp_basis) in expected.items():
        r = by_id[eid]
        assert r.status == exp_status, f"{scenario}:{eid} status={r.status} != {exp_status}"
        assert r.effective_ts == exp_ts, f"{scenario}:{eid} ts={r.effective_ts} != {exp_ts}"
        assert r.superseded_by == exp_by, f"{scenario}:{eid} superseded_by={r.superseded_by}"
        assert r.supersedes == exp_sup, f"{scenario}:{eid} supersedes={r.supersedes}"
        assert r.basis == exp_basis, f"{scenario}:{eid} basis={r.basis} != {exp_basis}"
        if exp_status == StateStatus.CONFLICT_UNRESOLVED:
            assert r.note.strip() != ""


def test_temporal_resolution_edge_cases_numeric_boundary_and_year_inference():
    # 1) 数字边界保护："1000ms" 不得误匹配 before="100ms"
    e1 = Event(
        id="E1", ts="2026-05-01", subject="服务A", action="设", object="超时", after="1000ms"
    )
    e2 = Event(
        id="E2",
        ts="2026-05-02",
        subject="服务B",
        action="改",
        object="超时",
        before="100ms",
        after="200ms",
    )
    res_num = {r.event_id: r for r in resolve_temporal_states([e1, e2])}
    assert res_num["E1"].status == StateStatus.ACTIVE
    assert res_num["E2"].status == StateStatus.ACTIVE

    # 2) T5 推算相邻年份：default_year=None 时从同批次已知年份 2024 推算，绝不硬编码 2026
    e_ref = Event(
        id="ER", ts="2024-08-01", subject="备份", action="设", object="周期", after="每日"
    )
    e_rel = Event(
        id="EL", ts="8月15日", subject="备份", action="改为", object="周期", after="每周"
    )
    res_yr = {r.event_id: r for r in resolve_temporal_states([e_ref, e_rel], default_year=None)}
    assert res_yr["EL"].effective_ts == "2024-08-15"
    assert res_yr["ER"].status == StateStatus.SUPERSEDED
    assert res_yr["EL"].status == StateStatus.ACTIVE

    # 3) T4 次级回退：ts="unknown" 且无 source_ts_map，但事件文本含内嵌日期，自动恢复日期
    e_old = Event(
        id="EO", ts="2026-08-10", subject="队列", action="定", object="选型", after="方案A"
    )
    e_txt = Event(
        id="ET",
        ts="unknown",
        subject="队列",
        action="改为",
        object="选型",
        after="2026-08-18切换为方案B",
    )
    res_txt = {r.event_id: r for r in resolve_temporal_states([e_old, e_txt])}
    assert res_txt["ET"].effective_ts == "2026-08-18"
    assert res_txt["EO"].status == StateStatus.SUPERSEDED
    assert res_txt["ET"].status == StateStatus.ACTIVE

    # 4) T1 负向边界：weak supersede 或压线 conf==0.6 的边不得触发 explicit_edge
    ew1 = Event(id="EW1", ts="unknown", subject="组件甲", action="定", object="配置", after="X")
    ew2 = Event(id="EW2", ts="unknown", subject="组件乙", action="定", object="配置", after="Y")
    weak_sup = CausalEdge(
        id="AW_SUP",
        from_event="EW1",
        to_event="EW2",
        type="supersede",
        strength="weak",
        confidence=0.9,
    )
    gate_sup = CausalEdge(
        id="AG_SUP",
        from_event="EW1",
        to_event="EW2",
        type="supersede",
        strength="strong",
        confidence=0.6,
    )
    for bad_edge in (weak_sup, gate_sup):
        res_bad = {r.event_id: r for r in resolve_temporal_states([ew1, ew2], [bad_edge])}
        assert res_bad["EW1"].status == StateStatus.ACTIVE
        assert res_bad["EW1"].basis == "standalone"
        assert res_bad["EW2"].basis == "standalone"


# ---------------------------------------------------------------------------
# 3. M1-11 QA 降级语义守卫负向单测 + why() 契约 100% 不变保护
# ---------------------------------------------------------------------------


def test_m1_11_qa_degradation_guard_blocks_weak_evolve_escape(assets_dir: Path, tmp_path: Path):
    """负向单测：单跳 weak evolve 反向边 (n_edges=1, conf=0.7, hops=0) 绝不可逃逸为 NONE。"""
    policy = load_fallback_policy(assets_dir / "fallback.yaml")

    weak_evolve_edge = TraversedEdge(
        edge_id="A_WEAK_EVOLVE",
        from_event="E1",
        to_event="E2",
        type="evolve",
        strength="weak",
        rationale="弱演进线索",
        confidence=0.7,
        direction="backward",
        expandable=False,
        hop_depth=1,
    )
    assert is_valid_causal_edge(weak_evolve_edge, conf_gate=0.6) is False
    assert has_valid_causal_evidence([weak_evolve_edge], conf_gate=0.6) is False

    tr_weak = TraversalResult(
        ok=True,
        start_event="E2",
        max_hops=3,
        events=[Event(id="E2", ts="2026-08-02"), Event(id="E1", ts="2026-08-01")],
        edges=[weak_evolve_edge],
    )
    # 1) QA 专用守卫必须严格判定为降级（WEAK_ONLY），绝不逃逸为 NONE
    qa_deg, sufficient = assess_qa_degradation(tr_weak, [weak_evolve_edge], policy, conf_gate=0.6)
    assert sufficient is False
    assert qa_deg.degraded is True
    assert qa_deg.degradation_class == DegradationClass.WEAK_ONLY
    assert qa_deg.metrics.n_edges == 1
    assert qa_deg.metrics.hops == 0

    # 2) 单跳 strong evolve（非因果类型）也不得解除 QA 降级
    strong_evolve = TraversedEdge(
        edge_id="A_STRONG_EVOLVE",
        from_event="E1",
        to_event="E2",
        type="evolve",
        strength="strong",
        confidence=0.9,
        direction="forward",
        expandable=True,
        hop_depth=1,
    )
    qa_deg_ev, suf_ev = assess_qa_degradation(tr_weak, [strong_evolve], policy, conf_gate=0.6)
    assert suf_ev is False
    assert qa_deg_ev.degraded is True
    assert qa_deg_ev.degradation_class == DegradationClass.NO_CHAIN

    # 3) pending cause (conf=0.5) 判 LOW_CONFIDENCE，绝不逃逸
    pending_cause = TraversedEdge(
        edge_id="A_PEND",
        from_event="E1",
        to_event="E2",
        type="cause",
        strength="pending",
        confidence=0.5,
        direction="backward",
        expandable=False,
        hop_depth=1,
    )
    qa_deg_p, suf_p = assess_qa_degradation(tr_weak, [pending_cause], policy, conf_gate=0.6)
    assert suf_p is False
    assert qa_deg_p.degraded is True
    assert qa_deg_p.degradation_class == DegradationClass.LOW_CONFIDENCE

    # 4) 主锚点无边但次锚点遍历出有效 strong cause 或 strong supersede -> 整题判有效不降级
    empty_primary = TraversalResult(ok=True, start_event="E0", max_hops=3, events=[], edges=[])
    strong_sup = TraversedEdge(
        edge_id="A_SUP",
        from_event="E1",
        to_event="E2",
        type="supersede",
        strength="strong",
        rationale="新方案替代旧方案",
        confidence=0.88,
        direction="backward",
        expandable=True,
        hop_depth=1,
    )
    qa_deg_ok, suf_ok = assess_qa_degradation(empty_primary, [strong_sup], policy, conf_gate=0.6)
    assert suf_ok is True
    assert qa_deg_ok.degraded is False
    assert qa_deg_ok.degradation_class == DegradationClass.NONE

    # 5) 核验 why() 保持原生 assess_degradation() 契约 100% 不变
    db_path = tmp_path / "why_contract.db"
    with CausalEngine(db_path, settings=JVSSettings(db_path=db_path, assets_dir=assets_dir)) as eng:
        eng.init()
        eng.ingest_events(
            [
                Event(id="E1", ts="2026-08-01", subject="S", action="A", object="O"),
                Event(id="E2", ts="2026-08-02", subject="S", action="B", object="O"),
            ]
        )
        eng.ingest_edges(
            [
                CausalEdge(
                    id="AW1",
                    from_event="E1",
                    to_event="E2",
                    type="evolve",
                    strength="weak",
                    confidence=0.7,
                )
            ],
            apply_gate=False,
        )
        res, why_deg = eng.why("E2", config=TraversalConfig(max_hops=3, allow_weak_expand=False))
        direct_deg = assess_degradation(res, policy)
        assert why_deg == direct_deg
        # 原生 why() 对单跳 weak(conf=0.7, hops=0) 因 fallback.yaml min_hops=2 仍保持原契约
        assert why_deg.degradation_class == DegradationClass.NONE


# ---------------------------------------------------------------------------
# 4. 零标签泄漏意图分类器 infer_question_intent() 与逐字节等值验证
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected_intent"),
    [
        ("该配置调整的出处在哪个文件？", QuestionIntent.EVIDENCE_LOCATE),
        ("请定位这条审批记录出自哪次会议", QuestionIntent.EVIDENCE_LOCATE),
        ("Which document is the source citation for this change?", QuestionIntent.EVIDENCE_LOCATE),
        ("我最初以为超时是100ms，是不是记错了？实际是多少？", QuestionIntent.CORRECTION),
        ("有人误记负责人是甲，实际是谁？", QuestionIntent.CORRECTION),
        ("为什么把连接池大小从50改成了200？", QuestionIntent.CAUSAL_UPDATE),
        ("消息队列后来改了吗？现在换成什么了？", QuestionIntent.CAUSAL_UPDATE),
        ("Why was the rollout postponed?", QuestionIntent.CAUSAL_UPDATE),
        ("临时凭证何时失效？时间窗口是多长？", QuestionIntent.TEMPORAL_STATE),
        ("周五的评审会取消了吗？最终定在什么时候？", QuestionIntent.TEMPORAL_STATE),
        ("今晚谁值班？", QuestionIntent.TEMPORAL_STATE),
        ("支付网关默认的重试次数是多少？", QuestionIntent.FACT_LOOKUP),
        ("核心接口的限流负责人是谁？", QuestionIntent.FACT_LOOKUP),
        ("", QuestionIntent.FACT_LOOKUP),
    ],
)
def test_infer_question_intent_linguistics(question: str, expected_intent: QuestionIntent):
    assert infer_question_intent(question) == expected_intent


def test_zero_label_leakage_across_question_types(tmp_path: Path, assets_dir: Path):
    """零标签泄漏铁证：同一问句传入不同 Question.type，prompt/intent/answer 必须逐字节一致。"""
    db_path = tmp_path / "zero_leak.db"
    h1 = hashlib.sha256(b"doc1").hexdigest()
    h2 = hashlib.sha256(b"doc2").hexdigest()
    settings = JVSSettings(db_path=db_path, assets_dir=assets_dir, v201_compat=False)

    with CausalEngine(db_path, settings=settings) as eng:
        eng.init()
        eng.store.ingest_events_and_source(
            [
                Event(
                    id="E1",
                    ts="2026-06-01",
                    type="decision",
                    subject="消息队列",
                    action="选定",
                    object="中间件",
                    after="RabbitMQ",
                    source_hash=h1,
                    corpus="周会",
                ),
                Event(
                    id="E2",
                    ts="2026-06-15",
                    type="change",
                    subject="消息队列",
                    action="切换为",
                    object="中间件",
                    before="RabbitMQ",
                    after="Kafka",
                    reason="高吞吐压测下需要分区堆积能力",
                    source_hash=h2,
                    corpus="周会",
                ),
            ],
            chunks=[
                SourceChunk(
                    chunk_id=f"{h1[:12]}:0",
                    source_hash=h1,
                    chunk_index=0,
                    ts="2026-06-01",
                    corpus="周会",
                    content="# 2026-06-01 周会\n初期消息队列选定 RabbitMQ。",
                ),
                SourceChunk(
                    chunk_id=f"{h2[:12]}:0",
                    source_hash=h2,
                    chunk_index=0,
                    ts="2026-06-15",
                    corpus="周会",
                    content=(
                        "# 2026-06-15 周会\n"
                        "因高吞吐压测需要分区堆积，消息队列从 RabbitMQ 切换为 Kafka。"
                    ),
                ),
            ],
        )
        eng.ingest_edges(
            [
                CausalEdge(
                    id="A1",
                    from_event="E1",
                    to_event="E2",
                    type="supersede",
                    strength="strong",
                    rationale="高吞吐压测需求促使从 RabbitMQ 切换至 Kafka",
                    confidence=0.92,
                )
            ]
        )

        q_text = "消息队列后来改了吗？现在换成什么了？"
        variants = [
            Question(qid="Q1", question=q_text, type="事实"),
            Question(qid="Q1", question=q_text, type="因果更新"),
            Question(qid="Q1", question=q_text, type="纠错"),
            Question(qid="Q1", question=q_text, type="证据定位"),
            Question(qid="Q1", question=q_text, type=None),
        ]
        baseline_prep = eng.prepare_qa(variants[0])
        baseline_ans = eng.ask(variants[0], use_llm=False)

        assert baseline_prep.question_intent == QuestionIntent.CAUSAL_UPDATE
        for q_var in variants[1:]:
            p = eng.prepare_qa(q_var)
            a = eng.ask(q_var, use_llm=False)
            assert p.question_intent == baseline_prep.question_intent
            assert p.prompt == baseline_prep.prompt
            assert p.prompt_sha256 == baseline_prep.prompt_sha256
            assert a.answer_text == baseline_ans.answer_text


# ---------------------------------------------------------------------------
# 5. v201_compat=True 冻结回归验证（C01 40/40 逐项 0 漂移）
# ---------------------------------------------------------------------------


def test_v201_compat_full_zero_drift_against_frozen_baseline_with_1c_1d_enabled(
    tmp_path: Path, assets_dir: Path
):
    """即便 1C/1D 开关为 True 且挂载语料索引，v201_compat=True 仍与 v2.0.1 基线 40/40 零漂移。"""
    repo_root = Path(__file__).resolve().parents[1]
    c01_dir = repo_root / "benchmarks" / "data" / "c01"
    baseline_path = repo_root / "benchmarks" / "baselines" / "v2.0.1" / "c01_offline_answers.jsonl"

    events = [
        Event.model_validate_json(ln)
        for ln in (c01_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    edges = [
        CausalEdge.model_validate_json(ln)
        for ln in (c01_dir / "edges.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    questions = [
        Question.model_validate_json(ln)
        for ln in (c01_dir / "questions.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    ref_by_qid = {
        row["qid"]: row
        for row in (
            json.loads(ln)
            for ln in baseline_path.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        )
    }

    corpus_idx = ReadOnlyCorpusIndex.from_directory(
        c01_dir / "corpus", manifest_path=c01_dir / "manifest.json"
    )
    db_path = tmp_path / "c01_frozen_compat.db"
    cfg = JVSSettings(
        db_path=db_path,
        assets_dir=assets_dir,
        v201_compat=True,
        enable_chunk_injection=True,
        enable_chunk_retrieval=True,
        enable_state_resolution=True,
        enable_intent_routing=True,
        qa_reverse_types=("cause", "trigger", "supersede"),
    )
    with CausalEngine(db_path, settings=cfg, corpus_index=corpus_idx) as eng:
        eng.init()
        eng.ingest_events(events)
        eng.ingest_edges(edges, apply_gate=False)
        for q in questions:
            qi = Question(qid=q.qid, question=q.question)
            prep = eng.prepare_qa(qi)
            ans = eng.ask(qi, use_llm=False)
            ref = ref_by_qid[q.qid]
            assert prep.source_chunks == []
            assert prep.state_resolutions == []
            assert prep.question_intent is None
            assert prep.causal_evidence_sufficient is None
            assert ans.anchors == ref["anchors"], f"{q.qid} anchors drift"
            assert len(prep.chain) == ref["chain_edges"], f"{q.qid} chain count drift"
            deg_cls = (
                ans.degradation.degradation_class.value
                if ans.degradation is not None
                else DegradationClass.NONE.value
            )
            assert deg_cls == ref["degradation_class"], f"{q.qid} degradation drift"
            assert ans.prompt_sha256 == ref["prompt_sha256"], f"{q.qid} prompt drift"
            assert ans.answer_text == ref["answer_text"], f"{q.qid} offline answer drift"


# ---------------------------------------------------------------------------
# 6. 离线抽取器 1B / 1C / 1D 真实消费差异、优先级修复、零 list_events 与拒答验证
# ---------------------------------------------------------------------------


def test_offline_extractive_consumes_1b_chunks_1c_states_and_1d_intents(
    tmp_path: Path, assets_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """端到端验证离线模式真实消费 1B/1C/1D（非空转），且 1C 扩展 0 次 list_events()。"""
    db_path = tmp_path / "offline_1bcd.db"
    h_old = hashlib.sha256(b"old-policy").hexdigest()
    h_new = hashlib.sha256(b"new-policy").hexdigest()
    h_corr = hashlib.sha256(b"corr-dialog").hexdigest()

    with CausalEngine(db_path, settings=JVSSettings(db_path=db_path, assets_dir=assets_dir)) as eng:
        eng.init()
        eng.store.ingest_events_and_source(
            [
                Event(
                    id="E_OLD",
                    ts="2026-05-01",
                    type="decision",
                    subject="签章校验机制",
                    action="采用",
                    object="摘要算法",
                    after="SHA1",
                    source_hash=h_old,
                    corpus="评审会",
                ),
                Event(
                    id="E_NEW",
                    ts="2026-06-10",
                    type="change",
                    subject="签章校验机制",
                    action="升级为",
                    object="摘要算法",
                    before="SHA1",
                    after="HMAC-SHA256",
                    reason="满足安全审计强校验合规要求",
                    source_hash=h_new,
                    corpus="评审会",
                ),
                Event(
                    id="E_CORR",
                    ts="2026-07-03",
                    type="decision",
                    subject="报表导出配额",
                    action="确认",
                    object="单次上限",
                    after="5万行",
                    source_hash=h_corr,
                    corpus="技术群",
                ),
            ],
            chunks=[
                SourceChunk(
                    chunk_id=f"{h_old[:12]}:0",
                    source_hash=h_old,
                    chunk_index=0,
                    ts="2026-05-01",
                    corpus="评审会",
                    content="# 2026-05-01 评审会\n一期签章校验机制暂用 SHA1 摘要算法。",
                ),
                SourceChunk(
                    chunk_id=f"{h_new[:12]}:0",
                    source_hash=h_new,
                    chunk_index=0,
                    ts="2026-06-10",
                    corpus="评审会",
                    content=(
                        "# 2026-06-10 评审会\n"
                        "由于安全审计要求，签章校验机制已由 SHA1 升级为 HMAC-SHA256，"
                        "密钥每90天轮换。"
                    ),
                ),
                SourceChunk(
                    chunk_id=f"{h_corr[:12]}:0",
                    source_hash=h_corr,
                    chunk_index=0,
                    ts="2026-07-03",
                    corpus="技术群",
                    content=(
                        "# 2026-07-03 技术群\n"
                        "小王:「我记得报表导出配额单次上限是1万行？」\n"
                        "小李:「不对，早不是1万行了，实际已经调整为5万行。」"
                    ),
                ),
            ],
        )

    # 1) 验证 1C 消费：即使无图边且问句带旧值词，1C 通过 timeline 发现并切换至 E_NEW
    cfg_no_1c = JVSSettings(
        db_path=db_path,
        assets_dir=assets_dir,
        enable_state_resolution=False,
        enable_chunk_injection=False,
        enable_chunk_retrieval=False,
    )
    cfg_with_1c = JVSSettings(
        db_path=db_path,
        assets_dir=assets_dir,
        enable_state_resolution=True,
        enable_chunk_injection=False,
        enable_chunk_retrieval=False,
        lexical_full_scan_limit=0,  # 强制走 FTS 候选池
    )
    q_state = "签章校验机制原来用SHA1，后来改成了什么？"
    with (
        CausalEngine(db_path, settings=cfg_no_1c, read_only=True) as e_no1c,
        CausalEngine(db_path, settings=cfg_with_1c, read_only=True) as e_1c,
    ):
        # 严守 10k 性能纪律：禁止调用 list_events()，验证 1C 扩展完全走 timeline 索引！
        def _forbid_list_events():
            raise AssertionError("1C 状态消歧严禁调用 list_events() 全表扫描！")

        monkeypatch.setattr(e_1c.store, "list_events", _forbid_list_events)

        ans_no1c = e_no1c.ask(q_state, use_llm=False)
        ans_1c = e_1c.ask(q_state, use_llm=False)
        assert "HMAC-SHA256" in ans_1c.answer_text
        assert "覆盖旧状态 E_OLD" in ans_1c.answer_text
        # 验证 anchor.reason 不再被 degradation.statement 吞掉！
        assert "满足安全审计强校验合规要求" in ans_1c.answer_text
        assert ans_1c.answer_text != ans_no1c.answer_text

    # 2) 验证 1B 消费：开启切片注入后离线答案补齐了结构化事件缺失的原文细节（密钥每90天轮换）
    cfg_with_1b = JVSSettings(
        db_path=db_path,
        assets_dir=assets_dir,
        enable_state_resolution=True,
        enable_chunk_injection=True,
    )
    with CausalEngine(db_path, settings=cfg_with_1b, read_only=True) as e_1b:
        ans_1b = e_1b.ask("签章校验机制的密钥轮换周期和摘要算法是什么？", use_llm=False)
        assert "90天轮换" in ans_1b.answer_text
        assert "HMAC-SHA256" in ans_1b.answer_text

        # 3) 验证 1D CORRECTION 消费：提取对话纠错对（含误记 1万行 与纠正 5万行）
        ans_corr = e_1b.ask("我最初以为报表导出配额单次上限是1万行，是不是记错了？", use_llm=False)
        assert "1万行" in ans_corr.answer_text
        assert "5万行" in ans_corr.answer_text
        assert "不对" in ans_corr.answer_text or "实际" in ans_corr.answer_text

        # 4) 验证 RuleEvaluator 三行格式 100% 兼容
        ev_sum = RuleEvaluator().evaluate(
            [ans_corr],
            {"Q000": GoldAnswer(cause="5万行", effect="5万行", evidence_hint="E_CORR")},
        )
        assert ev_sum.items[0].format_ok is True

        # 5) 验证无证据应拒答题严格拒答（即便问句包含泛词“方案/负责人/时间”）
        ans_abs = e_1b.ask("量子跃迁引擎的太空发射方案负责人和发射时间是什么？", use_llm=False)
        assert (
            "未找到相关事件" in ans_abs.answer_text
            or "无法确认" in ans_abs.answer_text
            or "暂无相关记录" in ans_abs.answer_text
        )


def test_offline_extractive_renders_unresolved_conflict_explicitly():
    """验证离线抽取器在面对 T7 CONFLICT_UNRESOLVED 时显式并列两方候选而不静默误选。"""
    e1 = Event(
        id="EC1",
        ts="2026-08-26",
        type="decision",
        subject="缓存策略",
        action="定为",
        object="TTL",
        after="60s",
        source_hash="a" * 64,
    )
    e2 = Event(
        id="EC2",
        ts="2026-08-26",
        type="decision",
        subject="缓存策略",
        action="定为",
        object="TTL",
        after="300s",
        source_hash="b" * 64,
    )
    resolutions = resolve_temporal_states([e1, e2])
    ans_text, _ = _offline_extractive_answer(
        e1,
        [],
        {"EC1": e1, "EC2": e2},
        None,
        question="缓存策略的TTL最终定为多少？",
        extra_anchors=[e2],
        state_resolutions=resolutions,
        question_intent=QuestionIntent.TEMPORAL_STATE,
        settings=JVSSettings(v201_compat=False),
    )
    assert "存在未解冲突" in ans_text
    assert "60s" in ans_text and "300s" in ans_text


def test_offline_extractive_respects_privacy_filter_and_intent_differences(
    tmp_path: Path, assets_dir: Path
):
    """验证离线通道绝不输出被 PrivacyGate 拦截的脏切片，且不同 QuestionIntent 输出有清晰差异。"""
    db_path = tmp_path / "offline_privacy_intent.db"
    h_doc = hashlib.sha256(b"mixed-privacy-doc").hexdigest()
    dirty_email = "secret_ops@" + "example.com"

    with CausalEngine(db_path, settings=JVSSettings(db_path=db_path, assets_dir=assets_dir)) as eng:
        eng.init()
        eng.store.ingest_events_and_source(
            [
                Event(
                    id="EP1",
                    ts="2026-07-10",
                    type="decision",
                    subject="日志归档策略",
                    action="设定",
                    object="保留天数",
                    after="30天",
                    source_hash=h_doc,
                    corpus="运维群",
                )
            ],
            chunks=[
                SourceChunk(
                    chunk_id=f"{h_doc[:12]}:0",
                    source_hash=h_doc,
                    chunk_index=0,
                    ts="2026-07-10",
                    corpus="运维群",
                    content=f"日志归档策略保留天数定为30天，请联系 {dirty_email} 审批。",
                ),
                SourceChunk(
                    chunk_id=f"{h_doc[:12]}:1",
                    source_hash=h_doc,
                    chunk_index=1,
                    ts="2026-07-10",
                    corpus="运维群",
                    content="日志归档策略保留天数统一设定为30天，超期自动转冷存储。",
                ),
            ],
        )

    cfg_on = JVSSettings(
        db_path=db_path,
        assets_dir=assets_dir,
        enable_intent_routing=True,
        chunk_privacy_filter=True,
        privacy_enabled=True,
    )
    cfg_off = JVSSettings(
        db_path=db_path,
        assets_dir=assets_dir,
        enable_intent_routing=False,
        chunk_privacy_filter=True,
        privacy_enabled=True,
    )
    with (
        CausalEngine(db_path, settings=cfg_on, read_only=True) as eng_on,
        CausalEngine(db_path, settings=cfg_off, read_only=True) as eng_off,
    ):
        prep_fact = eng_on.prepare_qa("日志归档策略的保留天数是多少？")
        ans_fact = eng_on.ask("日志归档策略的保留天数是多少？", use_llm=False)
        ans_no_intent = eng_off.ask("日志归档策略的保留天数是多少？", use_llm=False)
        ans_loc = eng_on.ask("日志归档策略保留天数这条记录的出处在哪个群？", use_llm=False)

        # 脏切片必须被剔除，离线答案绝不泄露敏感邮箱，但干净切片细节成功补齐
        assert prep_fact.filtered_chunks_count == 1
        assert dirty_email not in ans_fact.answer_text
        assert "自动转冷存储" in ans_fact.answer_text
        # 不同意图与开关产生可验证的清晰差异
        assert prep_fact.question_intent == QuestionIntent.FACT_LOOKUP
        assert "原文事实依据：" in ans_fact.answer_text
        assert "原文事实依据：" not in ans_no_intent.answer_text
        assert "[src: 运维群#" in ans_loc.answer_text


# ---------------------------------------------------------------------------
# 7. 深度对抗与边界回归测试（覆盖 T7 跨文档偏移、ρ 型环/分叉冲突、同日回滚、
#    小数/星期防误判、复合意图、半真半假诱导拒答、同 source_hash 补拉与补链闭环）
# ---------------------------------------------------------------------------


def test_t7_different_sources_with_chunk_offsets_and_schedule_periods_stay_conflict():
    """回归：不同 source_hash 各自的文档内字符偏移，以及 after 中的日程时段，绝不得击穿 T7 冲突。"""
    from jvs.application.qa import _build_chunk_time_and_order_maps

    ea = Event(
        id="EA",
        ts="2026-08-26",
        type="decision",
        subject="缓存策略",
        action="定为",
        object="TTL",
        after="60s",
        source_hash="a" * 64,
    )
    eb = Event(
        id="EB",
        ts="2026-08-26",
        type="decision",
        subject="缓存策略",
        action="定为",
        object="TTL",
        after="300s",
        source_hash="b" * 64,
    )
    ca = SourceChunk(
        chunk_id="aaaaaaaaaaaa:0",
        source_hash="a" * 64,
        chunk_index=0,
        ts="2026-08-26",
        content="# 2026-08-26 架构群\n今天下午确认缓存策略的TTL定为60s。",
    )
    cb = SourceChunk(
        chunk_id="bbbbbbbbbbbb:0",
        source_hash="b" * 64,
        chunk_index=0,
        ts="2026-08-26",
        content="# 2026-08-26 运维群\nTTL=300s。",
    )
    sts, cord = _build_chunk_time_and_order_maps([ea, eb], [ca, cb])
    res_map = {
        r.event_id: r
        for r in resolve_temporal_states([ea, eb], source_ts_map=sts, chunk_order_map=cord)
    }
    assert res_map["EA"].status == StateStatus.CONFLICT_UNRESOLVED
    assert res_map["EB"].status == StateStatus.CONFLICT_UNRESOLVED

    # 目标日程时段（今晚 vs 明日上午）绝不得被当成发言时段顺序
    e_s1 = Event(
        id="ES1",
        ts="2026-08-26",
        type="change",
        subject="发版窗口",
        action="改期",
        object="时间",
        after="今晚22点",
        source_hash="c" * 64,
    )
    e_s2 = Event(
        id="ES2",
        ts="2026-08-26",
        type="change",
        subject="发版窗口",
        action="改期",
        object="时间",
        after="明日上午10点",
        source_hash="d" * 64,
    )
    res_s = {r.event_id: r for r in resolve_temporal_states([e_s1, e_s2])}
    assert res_s["ES1"].status == StateStatus.CONFLICT_UNRESOLVED
    assert res_s["ES2"].status == StateStatus.CONFLICT_UNRESOLVED


def test_rho_cycle_and_fork_conflict_propagate_without_silent_single_winner():
    """回归：ρ 型环 (E1 -> E2 <-> E3) 与分叉冲突 (E1 -> {E2, E3}) 均绝不伪造单一胜者。"""
    from jvs.application.qa import render_qa_prompt

    # 1) ρ 型环路
    ec1 = Event(id="EC1", ts="2026-08-20", subject="路由", action="定", object="模式", after="V1")
    ec2 = Event(
        id="EC2",
        ts="2026-08-26",
        subject="路由",
        action="改",
        object="模式",
        after="V2",
        source_hash="1" * 64,
    )
    ec3 = Event(
        id="EC3",
        ts="2026-08-26",
        subject="路由",
        action="改",
        object="模式",
        after="V3",
        source_hash="2" * 64,
    )
    edges_rho = [
        CausalEdge(
            id="S1",
            from_event="EC1",
            to_event="EC2",
            type="supersede",
            strength="strong",
            confidence=0.9,
        ),
        CausalEdge(
            id="S2",
            from_event="EC2",
            to_event="EC3",
            type="supersede",
            strength="strong",
            confidence=0.9,
        ),
        CausalEdge(
            id="S3",
            from_event="EC3",
            to_event="EC2",
            type="supersede",
            strength="strong",
            confidence=0.9,
        ),
    ]
    res_rho = resolve_temporal_states([ec1, ec2, ec3], edges_rho)
    by_id = {r.event_id: r for r in res_rho}
    assert by_id["EC1"].status == StateStatus.SUPERSEDED
    assert by_id["EC1"].superseded_by is None
    assert "EC2" in by_id["EC1"].note and "EC3" in by_id["EC1"].note
    assert by_id["EC2"].status == StateStatus.CONFLICT_UNRESOLVED
    assert by_id["EC3"].status == StateStatus.CONFLICT_UNRESOLVED

    ans_rho, _ = _offline_extractive_answer(
        ec1,
        [],
        {"EC1": ec1, "EC2": ec2, "EC3": ec3},
        None,
        question="路由模式改成什么了？",
        state_resolutions=res_rho,
        settings=JVSSettings(v201_compat=False),
    )
    assert "存在未解冲突" in ans_rho
    assert "V2" in ans_rho and "V3" in ans_rho
    assert "EC2 / EC3" in ans_rho

    prompt_rho = render_qa_prompt(
        "路由模式改成什么了？",
        ec1,
        [],
        {"EC1": ec1, "EC2": ec2, "EC3": ec3},
        state_resolutions=res_rho,
    )
    assert "[已被覆盖旧状态 → 存在未解冲突] [EC1]" in prompt_rho

    # 2) 分叉至同日不同源互斥终态 E1 -> {E2, E3}
    ef1 = Event(id="EF1", ts="2026-08-20", subject="缓存", action="定", object="TTL", after="60s")
    ef2 = Event(
        id="EF2",
        ts="2026-08-26",
        subject="缓存",
        action="改",
        object="TTL",
        before="60s",
        after="120s",
        source_hash="3" * 64,
    )
    ef3 = Event(
        id="EF3",
        ts="2026-08-26",
        subject="缓存",
        action="改",
        object="TTL",
        before="60s",
        after="300s",
        source_hash="4" * 64,
    )
    res_fork = resolve_temporal_states([ef1, ef2, ef3])
    fork_by_id = {r.event_id: r for r in res_fork}
    assert fork_by_id["EF1"].status == StateStatus.SUPERSEDED
    assert fork_by_id["EF1"].superseded_by is None
    assert fork_by_id["EF2"].status == StateStatus.CONFLICT_UNRESOLVED
    assert fork_by_id["EF3"].status == StateStatus.CONFLICT_UNRESOLVED
    ans_fork, _ = _offline_extractive_answer(
        ef1,
        [],
        {"EF1": ef1, "EF2": ef2, "EF3": ef3},
        None,
        question="缓存TTL最终是多少？",
        state_resolutions=res_fork,
        settings=JVSSettings(v201_compat=False),
    )
    assert "存在未解冲突" in ans_fork
    assert "120s" in ans_fork and "300s" in ans_fork


def test_temporal_resolution_rollback_decimals_weekdays_context_year_and_cross_topic_guards():
    """回归：同日回滚不造假环、小数/版本号不误当日期、上下文年份优先、星期/跨主题防误覆盖。"""
    from jvs.application.qa import render_qa_prompt
    from jvs.domain.rules import _values_match

    # 1) 同日同源先改后回滚 (A->B 后 B->A)
    er1 = Event(
        id="ER1",
        ts="2026-08-26",
        subject="配置",
        action="改为",
        object="策略",
        before="方案A",
        after="方案B",
        source_hash="s" * 64,
    )
    er2 = Event(
        id="ER2",
        ts="2026-08-26",
        subject="配置",
        action="回滚",
        object="策略",
        before="方案B",
        after="方案A",
        source_hash="s" * 64,
    )
    res_rb = {
        r.event_id: r
        for r in resolve_temporal_states(
            [er1, er2], chunk_order_map={"ER1": (0, 10), "ER2": (0, 200)}
        )
    }
    assert res_rb["ER1"].status == StateStatus.SUPERSEDED
    assert res_rb["ER1"].superseded_by == "ER2"
    assert res_rb["ER2"].status == StateStatus.ACTIVE

    # 2) 小数/版本号/比值不得被误解析成日期
    ed1 = Event(
        id="ED1", ts="unknown", subject="超时", action="设为", object="阈值", after="1.5秒"
    )
    ed2 = Event(
        id="ED2",
        ts="unknown",
        subject="内核",
        action="升至",
        object="版本",
        after="升级到 3.11 版本",
    )
    ed3 = Event(
        id="ED3", ts="unknown", subject="配比", action="设为", object="比例", after="比例 3/5"
    )
    res_dec = {r.event_id: r for r in resolve_temporal_states([ed1, ed2, ed3])}
    assert res_dec["ED1"].effective_ts == "unknown"
    assert res_dec["ED2"].effective_ts == "unknown"
    assert res_dec["ED3"].effective_ts == "unknown"

    # 3) T5：当存在已知上下文年份 2024 时，即便 default_year=2026 也优先用上下文年份 2024
    ey1 = Event(id="EY1", ts="2024-08-01", subject="备份", action="设", object="周期", after="每日")
    ey2 = Event(id="EY2", ts="8月15日", subject="备份", action="改为", object="周期", after="每周")
    ey3 = Event(
        id="EY3", ts="2024-08-20", subject="备份", action="改为", object="周期", after="每月"
    )
    res_y = {r.event_id: r for r in resolve_temporal_states([ey1, ey2, ey3], default_year=2026)}
    assert res_y["EY2"].effective_ts == "2024-08-15"
    assert res_y["EY1"].status == StateStatus.SUPERSEDED
    assert res_y["EY2"].status == StateStatus.SUPERSEDED
    assert res_y["EY3"].status == StateStatus.ACTIVE

    # 4) 值域匹配星期/数字边界保护
    assert _values_match("本周三下午3点30分", "本周四下午3点30分") is False
    assert _values_match("方案1", "方案") is False
    assert _values_match("100ms", "200ms(原100ms)") is False

    # 5) 跨主题防误覆盖：共享前缀的非日程决策与空洞会议结束记录不得误覆盖
    ec_doc = Event(
        id="EDOC",
        ts="2026-04-10",
        type="decision",
        subject="支付网关 v2 技术文档",
        action="发布到",
        object="研发群",
        after="研发群",
    )
    ec_rel = Event(
        id="EREL",
        ts="2026-05-27",
        type="decision",
        subject="支付网关 v2 上线",
        action="采用",
        object="蓝绿发布",
        after="蓝绿发布",
    )
    ec_can = Event(
        id="ECAN",
        ts="2026-06-24",
        type="change",
        subject="合规方案评审会",
        action="取消",
        object="评审会",
        after="取消",
    )
    ec_end = Event(
        id="EEND",
        ts="2026-08-30",
        type="meeting",
        subject="评审会",
        action="结束",
        object=None,
        after=None,
    )
    res_ct = {
        r.event_id: r for r in resolve_temporal_states([ec_doc, ec_rel, ec_can, ec_end])
    }
    assert all(r.status == StateStatus.ACTIVE for r in res_ct.values())

    # 6) render_qa_prompt 不输出空状态摘要标题
    et5 = Event(id="ET5", ts="8月20日", subject="备份", action="设", object="周期", after="每日")
    res_t5 = resolve_temporal_states([et5], default_year=2025)
    p_t5 = render_qa_prompt("备份周期是什么？", et5, [], {"ET5": et5}, state_resolutions=res_t5)
    assert "时序状态演化消歧摘要" in p_t5
    assert "[最新有效状态] [ET5]" in p_t5


@pytest.mark.parametrize(
    ("question", "expected_intent"),
    [
        ("故障定位方案后来改成什么了？", QuestionIntent.CAUSAL_UPDATE),
        ("排查定位慢查询的原因是什么？", QuestionIntent.CAUSAL_UPDATE),
        ("故障定位工具的负责人是谁？", QuestionIntent.FACT_LOOKUP),
        ("消息来源为什么换成了Kafka？", QuestionIntent.CAUSAL_UPDATE),
        ("网关超时实际是多少？", QuestionIntent.FACT_LOOKUP),
        ("这次调整实际是为了什么？", QuestionIntent.CAUSAL_UPDATE),
        ("为什么需要纠正该配置？", QuestionIntent.CAUSAL_UPDATE),
        ("本周的部署方案后来改成什么了？", QuestionIntent.CAUSAL_UPDATE),
        ("今天把数据库连接池从50改成了多少？", QuestionIntent.CAUSAL_UPDATE),
        ("发版窗口改期了吗？", QuestionIntent.TEMPORAL_STATE),
        ("把消息队列的最终方案记成了什么？正确的最终方案是什么？", QuestionIntent.CORRECTION),
    ],
)
def test_infer_question_intent_adversarial_compound_questions(
    question: str, expected_intent: QuestionIntent
):
    assert infer_question_intent(question) == expected_intent


def test_grounded_evidence_rejects_semi_fabricated_traps_without_false_abstention():
    """回归：拦截单 ASCII 借词、实体前缀借词与库外专名等半真半假诱导题，不误杀合法追问与纠错题。"""
    from jvs.application.qa import _has_grounded_evidence

    ev_redis = Event(
        id="ER", ts="2026-06-01", subject="Redis 缓存", action="设置", object="TTL", after="60s"
    )
    ev_pool = Event(
        id="EP",
        ts="2026-06-01",
        subject="支付网关连接池",
        action="扩容",
        object="上限",
        after="200",
    )
    # 诱导拒答陷阱必须全部拦截
    traps = [
        ("Redis 集群的火星数据中心灾备演练预算负责人是谁？", [ev_redis]),
        ("支付网关连接池的火星节点预算审批流程是什么？", [ev_pool]),
        ("支付网关的 ZooKeeper 集群配置是什么？", [ev_pool]),
        ("连接池的太空发射预算审批人是谁？", [ev_pool]),
    ]
    for trap_q, trap_ancs in traps:
        assert _has_grounded_evidence(trap_q, trap_ancs, [], []) is False

    # 合法问句与纠错问句必须正常放行
    assert _has_grounded_evidence("Redis 缓存的 TTL 是多少？", [ev_redis], [], []) is True
    assert _has_grounded_evidence("支付网关连接池扩容上限是多少？", [ev_pool], [], []) is True
    assert (
        _has_grounded_evidence(
            "我最初以为缓存用的是 Memcached，是不是记错了？实际用的什么？",
            [ev_redis],
            [],
            [],
            intent=QuestionIntent.CORRECTION,
        )
        is True
    )


def test_prepare_1c_source_hash_expansion_isolates_topics_and_traces_winner_cause(
    tmp_path: Path, assets_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """端到端验证：同 source_hash 补拉同主题事件 + 隔离无关主题 + 新 ACTIVE 节点补跑因果链。"""
    db_path = tmp_path / "source_hash_and_winner_chain.db"
    h_doc = hashlib.sha256(b"combined-batch-doc").hexdigest()
    h_cause = hashlib.sha256(b"cause-alert-doc").hexdigest()

    with CausalEngine(db_path, settings=JVSSettings(db_path=db_path, assets_dir=assets_dir)) as eng:
        eng.init()
        eng.store.ingest_events_and_source(
            [
                # 旧锚点与新事件同 source_hash 且 subject 有前缀差异（“本周灰度发布” vs “灰度发布”）
                Event(
                    id="E_GRAY_OLD",
                    ts="2026-08-26",
                    type="schedule",
                    subject="本周灰度发布",
                    action="定在",
                    object="发布计划",
                    after="下午2点华东集群首轮灰度",
                    source_hash=h_doc,
                    corpus="合批文档",
                ),
                Event(
                    id="E_GRAY_NEW",
                    ts="2026-08-26",
                    type="schedule",
                    subject="灰度发布",
                    action="取消",
                    object="发布计划",
                    after="暂停上线",
                    source_hash=h_doc,
                    corpus="合批文档",
                ),
                # 同一合批文档中完全无关主题的一对覆盖事件，绝不可混入本次状态消歧
                Event(
                    id="E_OTHER_1",
                    ts="2026-08-20",
                    type="decision",
                    subject="日志采样率",
                    action="定为",
                    object="比例",
                    after="10%",
                    source_hash=h_doc,
                    corpus="合批文档",
                ),
                Event(
                    id="E_OTHER_2",
                    ts="2026-08-26",
                    type="change",
                    subject="日志采样率",
                    action="改为",
                    object="比例",
                    before="10%",
                    after="50%",
                    source_hash=h_doc,
                    corpus="合批文档",
                ),
                # 仅挂在 E_GRAY_NEW 上游的强原因事件（不在原始锚点中）
                Event(
                    id="E_ALERT",
                    ts="2026-08-26",
                    type="other",
                    subject="核心压测集群",
                    action="触发",
                    object="熔断告警",
                    after="P99飙升至3秒",
                    source_hash=h_cause,
                    corpus="监控群",
                ),
            ],
            chunks=[
                SourceChunk(
                    chunk_id=f"{h_doc[:12]}:0",
                    source_hash=h_doc,
                    chunk_index=0,
                    ts="2026-08-26",
                    corpus="合批文档",
                    content=(
                        "# 2026-08-26 研发群\n"
                        "本周灰度发布原定下午2点华东集群首轮灰度。\n"
                        "随后监控告警爆发，灰度发布计划紧急取消并暂停上线。"
                    ),
                )
            ],
        )
        eng.ingest_edges(
            [
                CausalEdge(
                    id="A_CAUSE_NEW",
                    from_event="E_ALERT",
                    to_event="E_GRAY_NEW",
                    type="cause",
                    strength="strong",
                    rationale="核心压测集群触发熔断告警导致暂停上线",
                    confidence=0.93,
                )
            ]
        )

    cfg = JVSSettings(
        db_path=db_path,
        assets_dir=assets_dir,
        anchor_k=1,  # 强制只召回 1 个主锚点 E_GRAY_OLD，验证 1C 自动同源补拉 + 补链闭环
        lexical_full_scan_limit=0,
    )
    with CausalEngine(db_path, settings=cfg, read_only=True) as eng:
        def _forbid_list_events():
            raise AssertionError("1C 状态消歧严禁调用 list_events()！")

        monkeypatch.setattr(eng.store, "list_events", _forbid_list_events)
        q_gray = "本周灰度发布原定下午2点华东集群首轮灰度，最终怎么样了？"
        prep = eng.prepare_qa(q_gray)
        ans = eng.ask(q_gray, use_llm=False)

        assert prep.anchors[0].id == "E_GRAY_OLD"
        res_ids = {r.event_id for r in prep.state_resolutions}
        # 同源同主题的 E_GRAY_NEW 必须被拉入并判 ACTIVE，无关主题的 E_OTHER_* 必须被严格隔离
        assert "E_GRAY_NEW" in res_ids
        assert "E_OTHER_1" not in res_ids and "E_OTHER_2" not in res_ids
        # 必须对新发现的 E_GRAY_NEW 补跑因果链，拿到 E_ALERT -> E_GRAY_NEW 并解除 M1-11 降级
        assert any(e.edge_id == "A_CAUSE_NEW" for e in prep.chain)
        assert prep.causal_evidence_sufficient is True
        assert prep.degradation is not None and prep.degradation.degraded is False
        assert "熔断告警" in ans.answer_text
        assert "暂停上线" in ans.answer_text
