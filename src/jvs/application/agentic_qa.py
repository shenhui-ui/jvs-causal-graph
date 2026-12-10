"""受步数预算约束的 Agentic 多步因果探查循环（默认关闭，不破坏确定性 QAService）。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from jvs.application.qa import (
    QAService,
    _build_chunk_time_and_order_maps,
    _extract_query_features,
    _extract_relevant_chunk_sentences,
    _has_grounded_evidence,
    _offline_extractive_answer,
    filter_source_chunks_for_privacy,
    render_qa_prompt,
)
from jvs.domain.models import (
    AgentActionType,
    AgentStepTrace,
    CausalEdge,
    DegradationAssessment,
    DegradationClass,
    DegradationMetrics,
    Event,
    PreparedQA,
    QAAnswer,
    QueryRewriteBatch,
    Question,
    QuestionIntent,
    SourceChunk,
    StateResolution,
    StateStatus,
    TraversedEdge,
)
from jvs.domain.rules import (
    assess_qa_degradation,
    infer_question_intent,
    is_valid_causal_edge,
    resolve_temporal_states,
)
from jvs.domain.traversal import trace_causal_chain

_REWRITE_STOP_PHRASES_RE = re.compile(
    r"(?:为什么|为何|什么原因|怎么回事|到底|究竟|请问|帮我查一下|查一下|告诉我|"
    r"后来|最终|目前|现在|之前|以前|当初|是不是|对不对|对吗|了吗|呢|吗|？|\?|！|!)"
)
_CJK_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,8}")
_CAUSAL_SENTENCE_CUE_RE = re.compile(
    r"(?:因为|由于|导致|触发|考虑到|为了|改为|改期|推迟|延期|提前|切换|替换|替代|"
    r"升级|降级|调整|取消|解决|压测|故障|报错|超时|瓶颈|原因|because|due\s+to|switched|changed)",
    re.IGNORECASE,
)


def _sha256_str(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _safe_ts_desc_key(ts: str | None) -> tuple[int, int]:
    """将日期字符串安全映射为升序排列下的“越新越靠前”键（无效/unknown 排最后）。"""
    if not ts or ts == "unknown":
        return (1, 0)
    try:
        d = date.fromisoformat(str(ts)[:10])
        return (0, -d.toordinal())
    except ValueError:
        return (1, 0)


def _focus_connected_nodes(
    anchors: Sequence[Event],
    chain: Sequence[TraversedEdge],
    state_resolutions: Sequence[StateResolution],
) -> tuple[set[str], bool]:
    """计算与首锚点焦点同连通分量的节点集，并识别首锚点是否处于未解冲突态。"""
    if not anchors:
        return set(), False
    primary = anchors[0]
    res_by_id = {r.event_id: r for r in state_resolutions}
    p_res = res_by_id.get(primary.id)

    is_unresolved_conflict = False
    focus_ids: set[str] = {primary.id}
    if p_res is not None:
        if p_res.status == StateStatus.CONFLICT_UNRESOLVED:
            is_unresolved_conflict = True
        elif p_res.status == StateStatus.SUPERSEDED:
            if p_res.superseded_by:
                w_res = res_by_id.get(p_res.superseded_by)
                if w_res is not None and w_res.status == StateStatus.CONFLICT_UNRESOLVED:
                    is_unresolved_conflict = True
                else:
                    focus_ids.add(p_res.superseded_by)
            else:
                is_unresolved_conflict = True
        elif p_res.status == StateStatus.ACTIVE and p_res.supersedes:
            focus_ids.add(p_res.supersedes[-1])

    connected: set[str] = set(focus_ids)
    changed = True
    while changed:
        changed = False
        for edge in chain:
            if edge.from_event in connected and edge.to_event not in connected:
                connected.add(edge.to_event)
                changed = True
            elif edge.to_event in connected and edge.from_event not in connected:
                connected.add(edge.from_event)
                changed = True
    return connected, is_unresolved_conflict


def _has_focus_connected_strong_edge(
    anchors: Sequence[Event],
    chain: Sequence[TraversedEdge],
    state_resolutions: Sequence[StateResolution],
    *,
    conf_gate: float,
) -> bool:
    """检查首锚点所在连通分量内是否真实存在有效强因果/覆盖边（对齐 qa.py 过滤口径）。"""
    if not anchors or not chain:
        return False
    connected, _ = _focus_connected_nodes(anchors, chain, state_resolutions)
    return any(
        is_valid_causal_edge(ed, conf_gate=conf_gate)
        and (ed.from_event in connected or ed.to_event in connected)
        for ed in chain
    )


def _promote_strong_anchor(
    anchors: list[Event],
    chain: Sequence[TraversedEdge],
    events_by_id: dict[str, Event],
    state_resolutions: Sequence[StateResolution],
    *,
    conf_gate: float,
    allowed_promote_subjects: Sequence[str] = (),
) -> bool:
    """当首锚点无连通强因边且不处于冲突态时，按双层守卫与确定性排序晋升最优强链锚点。

    安全守卫：
    - 层级 1（`anchors[1:]`）：由检索/改写直接命中的候选锚点，允许跨 subject（支持重命名实体）；
    - 层级 2（`events_by_id` 中非 `anchors` 节点，来自 Step 3 全周期 timeline 扩展）：
      当原首锚点有明确 subject 时，仅允许同 subject 或 LLM 显式 `focus_subjects` 晋升，
      严格阻断无关次锚点主体的历史强链劫持主锚点。
    """
    if not anchors or not chain:
        return False

    valid_strong = [ed for ed in chain if is_valid_causal_edge(ed, conf_gate=conf_gate)]
    if not valid_strong:
        return False

    connected, is_unresolved_conflict = _focus_connected_nodes(
        anchors, chain, state_resolutions
    )
    if is_unresolved_conflict:
        return False
    if any(ed.from_event in connected or ed.to_event in connected for ed in valid_strong):
        return False

    strong_from: set[str] = set()
    strong_to: set[str] = set()
    edges_by_node: dict[str, list[TraversedEdge]] = {}
    for ed in valid_strong:
        strong_from.add(ed.from_event)
        strong_to.add(ed.to_event)
        edges_by_node.setdefault(ed.from_event, []).append(ed)
        edges_by_node.setdefault(ed.to_event, []).append(ed)
    strong_nodes = strong_from | strong_to

    primary_subj = (anchors[0].subject or "").strip()
    allowed_subj_set = {s.strip() for s in allowed_promote_subjects if s and s.strip()}
    res_by_id = {r.event_id: r for r in state_resolutions}

    def _cand_key(ev: Event) -> tuple[Any, ...]:
        eid = ev.id
        if eid in strong_to and eid not in strong_from:
            endpoint_rank = 0
        elif eid in strong_to:
            endpoint_rank = 1
        else:
            endpoint_rank = 2

        ev_subj = (ev.subject or "").strip()
        same_subj_rank = 0 if (primary_subj and ev_subj == primary_subj) else 1
        res = res_by_id.get(eid)
        status_rank = 1 if (res is not None and res.status == StateStatus.SUPERSEDED) else 0

        inc_edges = edges_by_node.get(eid, ())
        best_edge_rank = min(
            (
                0 if (ed.rationale or "").strip() else 1,
                0 if str(ed.type or "").lower() in ("cause", "trigger") else 1,
                -(ed.confidence or 0.0),
            )
            for ed in inc_edges
        )
        reason_rank = 0 if (ev.reason or "").strip() else 1
        eff_ts = res.effective_ts if (res is not None and res.effective_ts != "unknown") else ev.ts
        ts_rank = _safe_ts_desc_key(eff_ts)
        return (
            endpoint_rank,
            same_subj_rank,
            status_rank,
            best_edge_rank,
            reason_rank,
            ts_rank,
            eid,
        )

    # 层级 1：优先从已检索命中的次锚点 anchors[1:] 中提权（允许跨 subject 覆盖重命名场景）
    tier1: list[tuple[tuple[Any, ...], int]] = []
    for idx, anc in enumerate(anchors[1:], start=1):
        if anc.id in strong_nodes:
            tier1.append((_cand_key(anc), idx))
    if tier1:
        tier1.sort(key=lambda item: item[0])
        best_idx = tier1[0][1]
        anchors.insert(0, anchors.pop(best_idx))
        return True

    # 层级 2：从 Step 3 timeline 扩展进入 events_by_id 的强链节点中按主体守卫提权
    existing_anchor_ids = {a.id for a in anchors}
    tier2: list[tuple[tuple[Any, ...], Event]] = []
    for eid in strong_nodes:
        if eid in existing_anchor_ids:
            continue
        ev = events_by_id.get(eid)
        if ev is None:
            continue
        ev_subj = (ev.subject or "").strip()
        if primary_subj and ev_subj != primary_subj and ev_subj not in allowed_subj_set:
            continue
        tier2.append((_cand_key(ev), ev))
    if tier2:
        tier2.sort(key=lambda item: item[0])
        anchors.insert(0, tier2[0][1])
        return True

    return False


def _offline_rewrite_queries(
    question: str,
    anchors: Sequence[Event],
    chain_events: Sequence[Event],
) -> tuple[list[str], list[str]]:
    """确定性离线 Query 改写与聚焦主体提取：无需 LLM 即可扩展跨命名实体与变更两端。"""
    rewrites: list[str] = []
    focus_subjects: list[str] = []
    seen_q: set[str] = {question.strip().casefold()}
    seen_subj: set[str] = set()

    def _add_query(q: str) -> None:
        cleaned = " ".join(q.split()).strip()
        if len(cleaned) >= 2 and cleaned.casefold() not in seen_q:
            seen_q.add(cleaned.casefold())
            rewrites.append(cleaned)

    def _add_subj(s: str | None) -> None:
        cleaned = (s or "").strip()
        if len(cleaned) >= 2 and cleaned not in seen_subj:
            seen_subj.add(cleaned)
            focus_subjects.append(cleaned)

    # 1) 剥离疑问虚词构造紧凑核心词查询
    compact = _REWRITE_STOP_PHRASES_RE.sub(" ", question)
    compact = re.sub(r"[，。、；：（）()【】「」『』\"']+", " ", compact)
    compact = " ".join(compact.split()).strip()
    if compact and compact != question.strip():
        _add_query(compact)

    # 2) 提取问句中的高区分度 ASCII 实体与中文实体短语，拆分局部聚焦查询（最多占 2 槽，
    # 为下方锚点反查保留配额）
    entities, _, spec_bg = _extract_query_features(question)
    cjk_phrases = [p for p in _CJK_TOKEN_RE.findall(compact) if len(p) >= 2]
    if entities:
        _add_query(" ".join(entities[:4]))
        for ent in entities[:1]:
            if cjk_phrases:
                _add_query(f"{ent} {cjk_phrases[0]}")
    elif len(cjk_phrases) >= 2:
        _add_query(" ".join(cjk_phrases[:3]))
    elif len(cjk_phrases) == 1:
        _add_query(cjk_phrases[0])
    elif spec_bg:
        _add_query(" ".join(sorted(spec_bg)[:4]))

    # 3) 基于已有锚点/链事件的 subject / object / before / after 反向扩展跨命名线索
    for ev in list(anchors[:3]) + list(chain_events[:4]):
        _add_subj(ev.subject)
        pivot_parts = [
            p.strip()
            for p in (ev.subject, ev.object, ev.before, ev.after)
            if p and p.strip()
        ]
        if pivot_parts:
            _add_query(" ".join(dict.fromkeys(pivot_parts[:3])))
        if ev.before and ev.before.strip():
            _add_query(f"{ev.subject or ''} {ev.before}".strip())
        if ev.after and ev.after.strip():
            _add_query(f"{ev.subject or ''} {ev.after}".strip())

    # 兜底把问句核心词也加入候选主体探测列表
    for cand in entities[:2] + cjk_phrases[:2]:
        _add_subj(cand)

    return rewrites[:4], focus_subjects[:5]


def _build_rewrite_prompt(question: str, anchors: Sequence[Event]) -> str:
    lines = [
        "你是时序因果图谱检索改写器。当前首轮检索未能定位充分的因果链或最新有效状态。",
        f"原始问题：{question}",
    ]
    if anchors:
        lines.append("首轮命中的部分线索事件（供提炼实体别名、旧值/新值与主体）：")
        for ev in anchors[:3]:
            lines.append(
                f"- [{ev.id}] ({ev.ts}) {ev.subject}|{ev.action}|{ev.object}"
                f" before={ev.before} after={ev.after}"
            )
    else:
        lines.append("首轮未命中任何图谱事件。")
    lines.append(
        "请输出 1~3 条更聚焦实体/组件别名/变更动作的检索改写问句（rewritten_queries），"
        "以及最可能相关的图谱主体名列表（focus_subjects）。严禁编造不存在的事实。"
    )
    return "\n".join(lines)


class AgenticCausalLoop:
    """受 `max_steps` 探查预算约束的 Agentic 多步因果探查状态机。

    状态流转：
    - Step 1 (`INITIAL_SEARCH`): 执行标准 `QAService.prepare()`，证据已充分则 1 步直出；
    - Step 2 (`REWRITE_QUERY`, 若预算允许且仍未充分): 执行离线/在线 Query 改写与增量检索、
      补充 BFS 遍历与时序状态消歧；
    - Step 3 (`EXPAND_TIMELINE`, 若预算允许且仍未充分): 突破 `neighbor_days` 窗口限制，
      跨全周期拉取相关主体的完整时间线与相邻边，重跑状态消歧与切片回表；
    - 收尾核验 (`VERIFY_EVIDENCE` / `FALLBACK_M1_11`): 二次核验落地证据；超预算仍无可靠
      因果或实体接地时严格触发 `M1-11` 优雅拒答。
    """

    def __init__(self, qa_service: QAService, *, max_steps: int = 3) -> None:
        self.qa_service = qa_service
        self.max_steps = max(1, int(max_steps))

    @staticmethod
    def _has_unexpanded_superseded_anchor(
        anchors: Sequence[Event],
        state_resolutions: Sequence[StateResolution],
        traversed_starts: set[str],
    ) -> bool:
        if not anchors or not state_resolutions:
            return False
        res_by_id = {r.event_id: r for r in state_resolutions}
        p_res = res_by_id.get(anchors[0].id)
        if p_res is None:
            return False
        if p_res.status == StateStatus.SUPERSEDED:
            if not p_res.superseded_by:
                return True
            return p_res.superseded_by not in traversed_starts
        return False

    def _is_evidence_sufficient(
        self,
        question: str,
        *,
        anchors: Sequence[Event],
        chain: Sequence[TraversedEdge],
        events_by_id: dict[str, Event],
        state_resolutions: Sequence[StateResolution],
        source_chunks: Sequence[SourceChunk],
        causal_sufficient: bool,
        intent: QuestionIntent | None,
        traversed_starts: set[str],
    ) -> bool:
        """统一判断当前收集到的图谱+切片证据是否已足够直接作答（决定 1 步直出或继续探查）。"""
        if not anchors:
            return False

        chain_events = [
            events_by_id[eid]
            for edge in chain
            for eid in (edge.from_event, edge.to_event)
            if eid in events_by_id
        ]
        grounded = _has_grounded_evidence(
            question, anchors, chain_events, source_chunks, intent=intent
        )
        if not grounded:
            return False

        if self._has_unexpanded_superseded_anchor(anchors, state_resolutions, traversed_starts):
            return False

        focus_causal_ok = causal_sufficient and _has_focus_connected_strong_edge(
            anchors,
            chain,
            state_resolutions,
            conf_gate=self.qa_service.settings.conf_gate,
        )
        if focus_causal_ok:
            return True

        # 检查是否存在通过状态消歧确认的最新覆盖节点且具备明确 reason 或原文因果句
        primary = anchors[0]
        res_by_id = {r.event_id: r for r in state_resolutions}
        active_ev = primary
        p_res = res_by_id.get(primary.id)
        if p_res is not None and p_res.status == StateStatus.SUPERSEDED and p_res.superseded_by:
            active_ev = events_by_id.get(p_res.superseded_by, primary)

        has_explicit_reason = bool(
            (active_ev.reason and active_ev.reason.strip())
            or (primary.reason and primary.reason.strip())
        )
        has_state_transition = any(
            r.status == StateStatus.SUPERSEDED for r in state_resolutions
        )

        # 显式因果更新问题：若图谱无强因果/覆盖边，仅当同时有状态覆盖 + 明确 reason 才提前收敛
        if intent == QuestionIntent.CAUSAL_UPDATE:
            return bool(has_explicit_reason and has_state_transition)

        # 时序状态问题：若既无强边也无状态覆盖且仅有旧孤立节点，鼓励做一次全周期探查确认是否已过期
        if intent == QuestionIntent.TEMPORAL_STATE:
            return bool(has_state_transition or (source_chunks and has_explicit_reason))

        # 事实查询 / 纠错 / 证据定位：首轮已扎实接地且具备原文切片或明确属性值即可 1 步直出
        return bool(source_chunks or active_ev.after or has_explicit_reason)

    def _should_trigger_m1_11_fallback(
        self,
        question: str,
        *,
        anchors: Sequence[Event],
        chain: Sequence[TraversedEdge],
        events_by_id: dict[str, Event],
        state_resolutions: Sequence[StateResolution],
        source_chunks: Sequence[SourceChunk],
        causal_sufficient: bool,
        degradation: DegradationAssessment | None,
        intent: QuestionIntent | None,
    ) -> tuple[bool, str]:
        """二次证据核验：超预算后若仍无可靠接地或因果依据，严格触发 M1-11 优雅拒答。"""
        if not anchors:
            return True, "多步探查耗尽预算后仍未检索到任何候选事件"

        chain_events = [
            events_by_id[eid]
            for edge in chain
            for eid in (edge.from_event, edge.to_event)
            if eid in events_by_id
        ]
        if not _has_grounded_evidence(
            question, anchors, chain_events, source_chunks, intent=intent
        ):
            return True, "多步探查耗尽预算后仍缺少与问句实体/核心诉求直接接地的图谱或原文证据"

        focus_causal_ok = causal_sufficient and _has_focus_connected_strong_edge(
            anchors,
            chain,
            state_resolutions,
            conf_gate=self.qa_service.settings.conf_gate,
        )
        if focus_causal_ok:
            return False, "已验证首锚点连通分量内存在有效强因果/覆盖证据链"

        primary = anchors[0]
        res_by_id = {r.event_id: r for r in state_resolutions}
        active_ev = primary
        superseded_ev: Event | None = None
        p_res = res_by_id.get(primary.id)
        if p_res is not None and p_res.status == StateStatus.SUPERSEDED and p_res.superseded_by:
            active_ev = events_by_id.get(p_res.superseded_by, primary)
            superseded_ev = primary

        has_node_reason = bool(
            (active_ev.reason and active_ev.reason.strip())
            or (primary.reason and primary.reason.strip())
        )
        chunk_sents, _ = _extract_relevant_chunk_sentences(
            question,
            source_chunks,
            active_ev=active_ev,
            superseded_ev=superseded_ev,
            intent=intent,
            max_sentences=2,
            max_chars=220,
        )
        has_causal_chunk = any(_CAUSAL_SENTENCE_CUE_RE.search(s) for s in chunk_sents)

        # 显式因果问句超预算后：主焦点连通分量无有效强因果链、
        # 且无节点 reason、无原文因果句 -> 严格触发 M1-11 拒答！
        if intent == QuestionIntent.CAUSAL_UPDATE:
            is_degraded = (degradation is None or degradation.degraded) or (not focus_causal_ok)
            if is_degraded and not has_node_reason and not has_causal_chunk:
                return (
                    True,
                    "因果探查超预算仍处于降级态（首锚点无连通强因果链、无节点 reason "
                    "且无原文因果依据），触发 M1-11 拒答",
                )

        return False, "二次核验通过（具备有效接地事实/原文或状态演进依据）"

    def _recompute_context(
        self,
        q_obj: Question,
        *,
        anchors: list[Event],
        events_by_id: dict[str, Event],
        state_events_map: dict[str, Event],
        chain: list[TraversedEdge],
        seen_pairs: set[tuple[str, str]],
        state_edges_map: dict[str, CausalEdge | TraversedEdge],
        traversed_starts: set[str],
        primary_traversal,
        allowed_promote_subjects: Sequence[str] = (),
    ) -> tuple[
        list[StateResolution],
        list[SourceChunk],
        int,
        DegradationAssessment | None,
        bool,
    ]:
        """合并新增节点/边后，重新运行状态消歧、主锚点安全提权、降级评估与原文切片回表。"""
        cfg = self.qa_service.settings
        tcfg = self.qa_service._traversal_config()

        def _resolve_states() -> list[StateResolution]:
            if cfg.v201_compat or not cfg.enable_state_resolution or not state_events_map:
                return []
            s_events = list(state_events_map.values())
            r_hashes = list(dict.fromkeys(ev.source_hash for ev in s_events if ev.source_hash))
            m_chunks: list[SourceChunk] = []
            resolve_fn = getattr(self.qa_service.retriever, "resolve_chunks_by_hashes", None)
            if callable(resolve_fn) and r_hashes:
                m_chunks = list(resolve_fn(r_hashes, max_chars=cfg.chunk_max_chars))
            sts_map, ord_map = _build_chunk_time_and_order_maps(s_events, m_chunks)
            return resolve_temporal_states(
                s_events,
                list(state_edges_map.values()),
                source_ts_map=sts_map,
                chunk_order_map=ord_map,
                default_year=cfg.default_year,
                conf_gate=cfg.conf_gate,
            )

        def _expand_superseded_primary(
            cur_resolutions: list[StateResolution],
        ) -> list[StateResolution]:
            """若当前首锚点被未遍历过的最新有效节点覆盖，补跑一次双向 BFS 并更新状态消歧。"""
            if not anchors or not cur_resolutions:
                return cur_resolutions
            res_map = {r.event_id: r for r in cur_resolutions}
            p_res = res_map.get(anchors[0].id)
            if (
                p_res is not None
                and p_res.status == StateStatus.SUPERSEDED
                and p_res.superseded_by
                and p_res.superseded_by not in traversed_starts
            ):
                winner_id = p_res.superseded_by
                traversed_starts.add(winner_id)
                w_res = trace_causal_chain(
                    winner_id,
                    self.qa_service.store.get_event,
                    self.qa_service.store.get_incident_edges,
                    tcfg,
                )
                added_more = False
                for ev in w_res.events:
                    events_by_id[ev.id] = ev
                    if ev.id not in state_events_map:
                        state_events_map[ev.id] = ev
                        added_more = True
                for edge in w_res.edges:
                    pair = (edge.from_event, edge.to_event)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        chain.append(edge)
                    if edge.edge_id not in state_edges_map:
                        state_edges_map[edge.edge_id] = edge
                        added_more = True
                if added_more:
                    return _resolve_states()
            return cur_resolutions

        state_resolutions = _resolve_states()
        state_resolutions = _expand_superseded_primary(state_resolutions)

        # 无条件执行带双层主体守卫的主锚点安全提权（解耦 prioritize_direct_edges 默认 False）
        promoted = _promote_strong_anchor(
            anchors,
            chain,
            events_by_id,
            state_resolutions,
            conf_gate=cfg.conf_gate,
            allowed_promote_subjects=allowed_promote_subjects,
        )
        if promoted:
            state_resolutions = _expand_superseded_primary(state_resolutions)

        if cfg.prioritize_direct_edges and anchors:
            anchor_ids = {a.id for a in anchors}
            chain.sort(
                key=lambda ed: (
                    0 if (ed.from_event in anchor_ids or ed.to_event in anchor_ids) else 1,
                    0 if ed.strength == "strong" else 1,
                    -(ed.confidence or 0.0),
                )
            )

        degradation: DegradationAssessment | None = None
        causal_sufficient = False
        if anchors:
            degradation, causal_sufficient = assess_qa_degradation(
                primary_traversal,
                chain,
                self.qa_service.fallback_policy,
                conf_gate=cfg.conf_gate,
                total_events=len(events_by_id),
            )

        chunk_targets: list[Event] = list(anchors)
        if state_resolutions and anchors:
            res_map = {r.event_id: r for r in state_resolutions}
            existing_ids = {e.id for e in chunk_targets}
            p_res = res_map.get(anchors[0].id)
            if p_res is not None and p_res.status == StateStatus.SUPERSEDED and p_res.superseded_by:
                w_ev = events_by_id.get(p_res.superseded_by)
                if w_ev is not None and w_ev.id not in existing_ids:
                    chunk_targets.insert(0, w_ev)
                    existing_ids.add(w_ev.id)
            for r in state_resolutions:
                if r.status == StateStatus.CONFLICT_UNRESOLVED and r.event_id not in existing_ids:
                    c_ev = events_by_id.get(r.event_id)
                    if c_ev is not None:
                        chunk_targets.insert(0, c_ev)
                        existing_ids.add(c_ev.id)

        source_chunks: list[SourceChunk] = []
        filtered_count = 0
        if (
            (not cfg.v201_compat)
            and cfg.enable_chunk_injection
            and chunk_targets
            and cfg.chunk_top_k > 0
        ):
            need_overfetch = cfg.chunk_privacy_filter and self.qa_service.privacy_gate.enabled
            fetch_k = (
                max(cfg.chunk_top_k * 3, cfg.chunk_top_k + 8)
                if need_overfetch
                else cfg.chunk_top_k
            )
            raw_chunks = self.qa_service.retriever.retrieve_chunks_for_events(
                q_obj.question,
                chunk_targets,
                top_k=fetch_k,
                max_chars=cfg.chunk_max_chars,
            )
            source_chunks, filtered_records = filter_source_chunks_for_privacy(
                raw_chunks,
                self.qa_service.privacy_gate,
                enabled=cfg.chunk_privacy_filter,
                max_keep=cfg.chunk_top_k,
            )
            filtered_count = len(filtered_records)

        return state_resolutions, source_chunks, filtered_count, degradation, causal_sufficient

    def _collect_evidence_refs(
        self,
        anchors: Sequence[Event],
        chain: Sequence[TraversedEdge],
        events_by_id: dict[str, Event],
        source_chunks: Sequence[SourceChunk],
    ) -> list[str]:
        refs: list[str] = []

        def _push(source_hash: str | None) -> None:
            if source_hash:
                ref = f"[src: workspace/events #{str(source_hash)[:12]}]"
                if ref not in refs:
                    refs.append(ref)

        for ev in anchors:
            _push(ev.source_hash)
        for edge in chain:
            for eid in (edge.from_event, edge.to_event):
                ev = events_by_id.get(eid)
                if ev is not None:
                    _push(ev.source_hash)
        for ch in source_chunks:
            _push(ch.source_hash)
        return refs

    def ask(self, question: Question | str, *, use_llm: bool = True) -> QAAnswer:
        """执行受步数预算约束的 Agentic 多步因果探查并输出带完整步骤轨迹的 QAAnswer。"""
        if use_llm and self.qa_service.llm is None:
            raise RuntimeError("use_llm=True requires a configured LLM client")

        q_obj = (
            question
            if isinstance(question, Question)
            else Question(qid="Q000", question=str(question))
        )
        cfg = self.qa_service.settings
        tcfg = self.qa_service._traversal_config()
        t_start = datetime.now(UTC)

        # ---- Step 1: 首轮标准确定性检索与图谱准备 ----
        prep: PreparedQA = self.qa_service.prepare(q_obj)
        anchors: list[Event] = list(prep.anchors)
        anchor_ids: set[str] = {ev.id for ev in anchors}
        chain: list[TraversedEdge] = list(prep.chain)
        seen_pairs: set[tuple[str, str]] = {(e.from_event, e.to_event) for e in chain}
        traversed_starts: set[str] = set(anchor_ids)
        neighbors = list(prep.neighbors)
        source_chunks: list[SourceChunk] = list(prep.source_chunks)
        state_resolutions: list[StateResolution] = list(prep.state_resolutions)
        degradation: DegradationAssessment | None = prep.degradation
        causal_sufficient: bool = bool(prep.causal_evidence_sufficient)
        intent: QuestionIntent | None = (
            prep.question_intent
            if prep.question_intent is not None
            else (
                infer_question_intent(q_obj.question)
                if ((not cfg.v201_compat) and cfg.enable_intent_routing)
                else None
            )
        )

        # 补齐首轮链与消歧涉及的所有事件对象
        events_by_id: dict[str, Event] = {ev.id: ev for ev in anchors}
        extra_ids: set[str] = {
            *(e.from_event for e in chain),
            *(e.to_event for e in chain),
            *(r.event_id for r in state_resolutions),
            *(r.superseded_by for r in state_resolutions if r.superseded_by),
        }
        for r in state_resolutions:
            extra_ids.update(r.supersedes)
        missing_ids = [eid for eid in extra_ids if eid not in events_by_id]
        if missing_ids:
            events_by_id.update(self.qa_service.store.get_events_by_ids(missing_ids))

        state_events_map: dict[str, Event] = dict(events_by_id)
        state_edges_map: dict[str, CausalEdge | TraversedEdge] = {e.edge_id: e for e in chain}
        primary_traversal = (
            trace_causal_chain(
                anchors[0].id,
                self.qa_service.store.get_event,
                self.qa_service.store.get_incident_edges,
                tcfg,
            )
            if anchors
            else None
        )

        step1_sufficient = self._is_evidence_sufficient(
            q_obj.question,
            anchors=anchors,
            chain=chain,
            events_by_id=events_by_id,
            state_resolutions=state_resolutions,
            source_chunks=source_chunks,
            causal_sufficient=causal_sufficient,
            intent=intent,
            traversed_starts=traversed_starts,
        )

        steps: list[AgentStepTrace] = [
            AgentStepTrace(
                step=1,
                action=AgentActionType.INITIAL_SEARCH,
                query=q_obj.question,
                detail=(
                    "首轮检索证据充分，1 步直出"
                    if step1_sufficient
                    else "首轮检索证据不足或处于降级态，准备进入多步探查"
                ),
                anchors_found=len(anchors),
                edges_found=len(chain),
                chunks_found=len(source_chunks),
                degradation_class=(
                    degradation.degradation_class if degradation else DegradationClass.NO_CHAIN
                ),
                evidence_sufficient=step1_sufficient,
            )
        ]

        explore_steps = 1
        current_sufficient = step1_sufficient
        focus_subjects: list[str] = []
        llm_focus_subjects: list[str] = []

        # ---- Step 2: Query 改写与增量检索扩展 ----
        if not current_sufficient and explore_steps < self.max_steps:
            explore_steps += 1
            rewritten_queries: list[str] = []
            rewrite_note = ""

            if use_llm and self.qa_service.llm is not None:
                rw_prompt = _build_rewrite_prompt(q_obj.question, anchors)
                # 严守 Fail-Closed：LLM 改写调用前必须先过 PrivacyGate
                self.qa_service.privacy_gate.assert_outbound(
                    rw_prompt, where=f"agentic/rewrite/{q_obj.qid}"
                )
                rw_batch = self.qa_service.llm.complete_structured(
                    [{"role": "user", "content": rw_prompt}],
                    QueryRewriteBatch,
                )
                rewritten_queries = [
                    q.strip() for q in rw_batch.rewritten_queries if q and q.strip()
                ][:4]
                cleaned_llm_subjects = [
                    s.strip() for s in rw_batch.focus_subjects if s and s.strip()
                ]
                focus_subjects.extend(cleaned_llm_subjects)
                llm_focus_subjects.extend(cleaned_llm_subjects)
                rewrite_note = rw_batch.rationale or "LLM 结构化改写查询"

            if not rewritten_queries:
                chain_evs = [
                    events_by_id[eid]
                    for edge in chain
                    for eid in (edge.from_event, edge.to_event)
                    if eid in events_by_id
                ]
                rewritten_queries, off_subjects = _offline_rewrite_queries(
                    q_obj.question, anchors, chain_evs
                )
                focus_subjects.extend(off_subjects)
                rewrite_note = "确定性规则拆解核心实体与锚点关联词改写"

            new_anchors_added = 0
            for rq in rewritten_queries:
                hits = self.qa_service.retriever.retrieve(rq, k=cfg.anchor_k)
                for h in hits:
                    ev = h.event
                    if ev.id not in anchor_ids:
                        anchor_ids.add(ev.id)
                        anchors.append(ev)
                        events_by_id[ev.id] = ev
                        state_events_map[ev.id] = ev
                        new_anchors_added += 1
                    if ev.id not in traversed_starts:
                        traversed_starts.add(ev.id)
                        tr = trace_causal_chain(
                            ev.id,
                            self.qa_service.store.get_event,
                            self.qa_service.store.get_incident_edges,
                            tcfg,
                        )
                        if primary_traversal is None and tr.ok:
                            primary_traversal = tr
                        for tev in tr.events:
                            events_by_id[tev.id] = tev
                            state_events_map[tev.id] = tev
                        for edge in tr.edges:
                            pair = (edge.from_event, edge.to_event)
                            if pair not in seen_pairs:
                                seen_pairs.add(pair)
                                chain.append(edge)
                            state_edges_map[edge.edge_id] = edge

            if new_anchors_added > 0 or chain:
                (
                    state_resolutions,
                    source_chunks,
                    _,
                    degradation,
                    causal_sufficient,
                ) = self._recompute_context(
                    q_obj,
                    anchors=anchors,
                    events_by_id=events_by_id,
                    state_events_map=state_events_map,
                    chain=chain,
                    seen_pairs=seen_pairs,
                    state_edges_map=state_edges_map,
                    traversed_starts=traversed_starts,
                    primary_traversal=primary_traversal,
                    allowed_promote_subjects=llm_focus_subjects,
                )
                anchor_ids.update(a.id for a in anchors)

            current_sufficient = self._is_evidence_sufficient(
                q_obj.question,
                anchors=anchors,
                chain=chain,
                events_by_id=events_by_id,
                state_resolutions=state_resolutions,
                source_chunks=source_chunks,
                causal_sufficient=causal_sufficient,
                intent=intent,
                traversed_starts=traversed_starts,
            )
            steps.append(
                AgentStepTrace(
                    step=len(steps) + 1,
                    action=AgentActionType.REWRITE_QUERY,
                    query=" | ".join(rewritten_queries),
                    detail=f"{rewrite_note}；新增锚点 {new_anchors_added} 条",
                    anchors_found=len(anchors),
                    edges_found=len(chain),
                    chunks_found=len(source_chunks),
                    degradation_class=(
                        degradation.degradation_class if degradation else DegradationClass.NO_CHAIN
                    ),
                    evidence_sufficient=current_sufficient,
                )
            )

        # ---- Step 3: 跨全周期 Timeline 扩展探查（突破 neighbor_days 局部窗口） ----
        if not current_sufficient and explore_steps < self.max_steps:
            explore_steps += 1
            candidate_subjects: list[str] = []
            seen_s: set[str] = set()

            def _push_subj(s: str | None) -> None:
                cleaned = (s or "").strip()
                if len(cleaned) >= 2 and cleaned not in seen_s:
                    seen_s.add(cleaned)
                    candidate_subjects.append(cleaned)

            for ev in anchors[:4]:
                _push_subj(ev.subject)
            for s in focus_subjects:
                _push_subj(s)

            # 若仍缺主体，利用已召回事件或问句关键短语探测候选主体
            if not candidate_subjects:
                _, off_subjects = _offline_rewrite_queries(q_obj.question, anchors, [])
                for s in off_subjects:
                    _push_subj(s)

            timeline_added = 0
            explored_subjects: list[str] = []
            for subj in candidate_subjects[:5]:
                try:
                    tl = self.qa_service.store.timeline(subject=subj)
                except ValueError:
                    continue
                if not tl.events:
                    continue
                explored_subjects.append(subj)
                items = tl.events
                if len(items) > 40:
                    items = items[:10] + items[-30:]
                for item in items:
                    ev = item.event
                    if ev.id not in state_events_map:
                        timeline_added += 1
                    events_by_id[ev.id] = ev
                    state_events_map[ev.id] = ev
                    # 将跨周期新发现的同主体关键事件纳入遍历检查
                    if ev.id not in traversed_starts:
                        traversed_starts.add(ev.id)
                        tr = trace_causal_chain(
                            ev.id,
                            self.qa_service.store.get_event,
                            self.qa_service.store.get_incident_edges,
                            tcfg,
                        )
                        if primary_traversal is None and tr.ok:
                            primary_traversal = tr
                        for tev in tr.events:
                            events_by_id[tev.id] = tev
                            state_events_map[tev.id] = tev
                        for edge in tr.edges:
                            pair = (edge.from_event, edge.to_event)
                            if pair not in seen_pairs:
                                seen_pairs.add(pair)
                                chain.append(edge)
                            state_edges_map[edge.edge_id] = edge
                    for inc_edge in self.qa_service.store.get_incident_edges(ev.id):
                        if (
                            inc_edge.id not in state_edges_map
                            and inc_edge.from_event in state_events_map
                            and inc_edge.to_event in state_events_map
                        ):
                            state_edges_map[inc_edge.id] = inc_edge

                # 若原本无锚点，将跨周期 timeline 的最新事件补充为主锚点
                if not anchors and items:
                    latest_ev = items[-1].event
                    anchors.append(latest_ev)
                    anchor_ids.add(latest_ev.id)

            if timeline_added > 0 or explored_subjects:
                (
                    state_resolutions,
                    source_chunks,
                    _,
                    degradation,
                    causal_sufficient,
                ) = self._recompute_context(
                    q_obj,
                    anchors=anchors,
                    events_by_id=events_by_id,
                    state_events_map=state_events_map,
                    chain=chain,
                    seen_pairs=seen_pairs,
                    state_edges_map=state_edges_map,
                    traversed_starts=traversed_starts,
                    primary_traversal=primary_traversal,
                    allowed_promote_subjects=llm_focus_subjects,
                )
                anchor_ids.update(a.id for a in anchors)

            current_sufficient = self._is_evidence_sufficient(
                q_obj.question,
                anchors=anchors,
                chain=chain,
                events_by_id=events_by_id,
                state_resolutions=state_resolutions,
                source_chunks=source_chunks,
                causal_sufficient=causal_sufficient,
                intent=intent,
                traversed_starts=traversed_starts,
            )
            steps.append(
                AgentStepTrace(
                    step=len(steps) + 1,
                    action=AgentActionType.EXPAND_TIMELINE,
                    query=", ".join(explored_subjects) if explored_subjects else "(无匹配主体)",
                    detail=(
                        f"跨全周期时间线扩展主体 {len(explored_subjects)} 个，"
                        f"新增事件 {timeline_added} 条"
                    ),
                    anchors_found=len(anchors),
                    edges_found=len(chain),
                    chunks_found=len(source_chunks),
                    degradation_class=(
                        degradation.degradation_class if degradation else DegradationClass.NO_CHAIN
                    ),
                    evidence_sufficient=current_sufficient,
                )
            )

        # ---- 终步二次证据核验与超预算 M1-11 优雅拒答 ----
        need_fallback, verify_reason = self._should_trigger_m1_11_fallback(
            q_obj.question,
            anchors=anchors,
            chain=chain,
            events_by_id=events_by_id,
            state_resolutions=state_resolutions,
            source_chunks=source_chunks,
            causal_sufficient=causal_sufficient,
            degradation=degradation,
            intent=intent,
        )

        if need_fallback:
            if degradation is None:
                no_chain_spec = self.qa_service.fallback_policy.classes["no_chain"]
                degradation = DegradationAssessment(
                    degraded=True,
                    degradation_class=DegradationClass.NO_CHAIN,
                    matched_classes=[DegradationClass.NO_CHAIN],
                    statement=no_chain_spec.statement.format(
                        n_edges=0,
                        n_events=len(events_by_id),
                        max_confidence=None,
                        min_confidence=None,
                        threshold=cfg.conf_gate,
                        hops=0,
                    ),
                    metrics=DegradationMetrics(
                        n_edges=0,
                        n_events=len(events_by_id),
                        n_expandable=0,
                    ),
                )
            steps.append(
                AgentStepTrace(
                    step=len(steps) + 1,
                    action=AgentActionType.FALLBACK_M1_11,
                    query=q_obj.question,
                    detail=verify_reason,
                    anchors_found=len(anchors),
                    edges_found=len(chain),
                    chunks_found=len(source_chunks),
                    degradation_class=degradation.degradation_class,
                    evidence_sufficient=False,
                )
            )
            deg_stmt = degradation.statement or "未在图谱或原文中找到可靠因果链"
            abstain_text = (
                f"原因：证据不足（{deg_stmt}）。[降级:{degradation.degradation_class.value}]\n"
                "结果：经多步探查仍无法确认可靠因果结论，按 M1-11 策略拒答。\n"
                "证据：无直接相关可靠证据"
            )
            latency_ms = int((datetime.now(UTC) - t_start).total_seconds() * 1000)
            return QAAnswer(
                qid=q_obj.qid,
                question=q_obj.question,
                answer_text=abstain_text,
                evidence_chain=[],
                anchors=[a.id for a in anchors],
                degradation=degradation,
                latency_ms=latency_ms,
                pipeline_ok=True,
                prompt_sha256=prep.prompt_sha256,
                trace=(
                    f"mode=agentic-{'llm' if use_llm else 'offline'} "
                    f"explore={explore_steps}/{self.max_steps} steps={len(steps)} "
                    f"fallback={degradation.degradation_class.value}"
                ),
                agent_steps=steps,
            )

        # 多步探查后核验通过时记录 VERIFY_EVIDENCE（1 步直出保持 len(agent_steps)==1 零冗余）
        if explore_steps > 1:
            steps.append(
                AgentStepTrace(
                    step=len(steps) + 1,
                    action=AgentActionType.VERIFY_EVIDENCE,
                    query=q_obj.question,
                    detail=verify_reason,
                    anchors_found=len(anchors),
                    edges_found=len(chain),
                    chunks_found=len(source_chunks),
                    degradation_class=(
                        degradation.degradation_class if degradation else DegradationClass.NONE
                    ),
                    evidence_sufficient=True,
                )
            )

        # 用最终汇聚的增强证据重渲染 Prompt
        primary = anchors[0]
        final_prompt = render_qa_prompt(
            q_obj,
            primary,
            chain,
            events_by_id,
            extra_anchors=anchors[1:],
            neighbors=neighbors,
            source_chunks=source_chunks,
            state_resolutions=state_resolutions,
            question_intent=intent,
            settings=cfg,
        )
        final_prompt_sha = _sha256_str(final_prompt)
        ev_refs = self._collect_evidence_refs(anchors, chain, events_by_id, source_chunks)

        if not use_llm:
            ans_text, offline_chain = _offline_extractive_answer(
                primary,
                chain,
                events_by_id,
                degradation,
                question=q_obj.question,
                extra_anchors=anchors[1:],
                source_chunks=source_chunks,
                state_resolutions=state_resolutions,
                question_intent=intent,
                settings=cfg,
            )
            latency_ms = int((datetime.now(UTC) - t_start).total_seconds() * 1000)
            return QAAnswer(
                qid=q_obj.qid,
                question=q_obj.question,
                answer_text=ans_text,
                evidence_chain=offline_chain or ev_refs,
                anchors=[a.id for a in anchors],
                degradation=degradation,
                latency_ms=latency_ms,
                pipeline_ok=True,
                prompt_sha256=final_prompt_sha,
                trace=(
                    f"mode=agentic-offline explore={explore_steps}/{self.max_steps} "
                    f"steps={len(steps)} anchors={len(anchors)} edges={len(chain)} "
                    f"chunks={len(source_chunks)}"
                ),
                agent_steps=steps,
            )

        assert self.qa_service.llm is not None
        # 严守 Fail-Closed：最终作答前再次通过 PrivacyGate
        self.qa_service.privacy_gate.assert_outbound(
            final_prompt, where=f"agentic/ask/{q_obj.qid}"
        )
        answer_text = self.qa_service.llm.complete_text(
            [{"role": "user", "content": final_prompt}]
        )
        latency_ms = int((datetime.now(UTC) - t_start).total_seconds() * 1000)
        return QAAnswer(
            qid=q_obj.qid,
            question=q_obj.question,
            answer_text=answer_text,
            evidence_chain=ev_refs,
            anchors=[a.id for a in anchors],
            degradation=degradation,
            latency_ms=latency_ms,
            pipeline_ok=bool(answer_text.strip()),
            prompt_sha256=final_prompt_sha,
            trace=(
                f"mode=agentic-llm model={self.qa_service.llm.model_name} "
                f"explore={explore_steps}/{self.max_steps} steps={len(steps)} "
                f"anchors={len(anchors)} edges={len(chain)}"
            ),
            agent_steps=steps,
        )
