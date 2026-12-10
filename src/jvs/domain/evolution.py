"""纯领域增量记忆演化规则：确定性 ID 生成、幂等去重、冲突检测与受控演化边推断。"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

from jvs.domain.models import (
    CausalEdge,
    ConflictAlert,
    EdgeStrength,
    EdgeType,
    Event,
    EventEvolutionAssessment,
    IncrementalRelation,
)
from jvs.domain.rules import (
    _bigram_dice,
    _event_state_differs,
    _events_same_topic,
    _has_revision_semantics,
    _has_terminal_semantics,
    _is_meaningful_value,
    _is_value_chain_override,
    _norm_value,
    _values_match,
    is_valid_time_order,
    parse_confidence,
)

_RESOLVE_MARKERS: tuple[str, ...] = (
    "修复",
    "解决",
    "恢复",
    "消缺",
    "闭环",
    "消除",
    "已处理",
    "已修复",
    "已解决",
    "关闭故障",
    "fixed",
    "resolved",
    "recovered",
    "mitigated",
    "patched",
)

_ISSUE_MARKERS: tuple[str, ...] = (
    "故障",
    "报错",
    "异常",
    "超时",
    "失败",
    "阻塞",
    "瓶颈",
    "抖动",
    "积压",
    "告警",
    "雪崩",
    "泄漏",
    "风险",
    "bug",
    "error",
    "timeout",
    "failure",
    "incident",
    "issue",
    "outage",
)


def _core_event_signature(ev: Event) -> str:
    """不含 reason 与 id 的核心语义签名，用于去重时允许新事件无损补充 reason。"""
    parts = [
        _norm_value(ev.subject),
        _norm_value(ev.action),
        _norm_value(ev.object),
        _norm_value(ev.before),
        _norm_value(ev.after),
    ]
    return "|".join(parts)


def _core_search_blob(ev: Event) -> str:
    parts = [ev.subject, ev.action, ev.object, ev.before, ev.after]
    return " ".join(str(p) for p in parts if p)


def _has_resolve_semantics(ev: Event) -> bool:
    if str(ev.type or "").strip().lower() == "bugfix":
        return True
    blob = " ".join(str(p) for p in (ev.action, ev.object, ev.after) if p).casefold()
    return any(mk in blob for mk in _RESOLVE_MARKERS)


def _has_issue_semantics(ev: Event) -> bool:
    blob = " ".join(str(p) for p in (ev.action, ev.object, ev.after, ev.reason) if p).casefold()
    return any(mk in blob for mk in _ISSUE_MARKERS)


def _same_temporal_bucket_for_dedup(e1: Event, e2: Event) -> bool:
    """判断两条事件是否处于同一去重时间桶（同日、同 source_hash 或双方均为 unknown）。"""
    t1 = (e1.ts or "unknown").strip()[:10]
    t2 = (e2.ts or "unknown").strip()[:10]
    if t1 != "unknown" and t2 != "unknown":
        return t1 == t2
    if e1.source_hash and e2.source_hash and e1.source_hash == e2.source_hash:
        return True
    return t1 == "unknown" and t2 == "unknown"


def _same_value_or_empty(v1: str | None, v2: str | None) -> bool:
    m1, m2 = _is_meaningful_value(v1), _is_meaningful_value(v2)
    if not m1 and not m2:
        return True
    if m1 and m2:
        return _norm_value(v1) == _norm_value(v2) or _values_match(v1, v2)
    return False


def make_deterministic_event_id(event: Event, *, prefix: str = "E") -> str:
    """基于规范化事件内容生成确定性短哈希 ID，消除 len(existing)+1 并发碰撞风险。"""
    payload = "|".join(
        [
            (event.ts or "unknown").strip(),
            str(event.type or "").strip().lower(),
            _norm_value(event.subject),
            _norm_value(event.action),
            _norm_value(event.object),
            _norm_value(event.before),
            _norm_value(event.after),
            (event.corpus or "").strip(),
            (event.source_hash or "").strip()[:16],
        ]
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}_{digest}"


def make_deterministic_edge_id(
    from_event: str,
    to_event: str,
    edge_type: str | EdgeType,
    *,
    prefix: str = "CE",
) -> str:
    """基于起止事件与边类型生成确定性边 ID，确保多次增量合并幂等去重。"""
    payload = f"{from_event.strip()}|{to_event.strip()}|{str(edge_type).strip().lower()}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}_{digest}"


def _ts_sort_key(ev: Event) -> tuple[int, str, str]:
    ts = (ev.ts or "unknown").strip()
    return (0 if ts == "unknown" else 1, ts, ev.id)


def classify_event_evolution(
    existing_events: Sequence[Event],
    incoming_event: Event,
    *,
    conf_gate: float = 0.6,
    allow_rule_strong: bool = False,
) -> EventEvolutionAssessment:
    """将单条增量新事件与存量候选集合比对，输出去重、冲突告警与受控规则推断边。

    安全与置信度分级原则：
    1. 强值域闭环（`existing.after ≈ incoming.before` 且产生新值/终结状态，且置信度 >= 0.70）：
       - `allow_rule_strong=True` 时给 `strong (0.82)`；
       - `allow_rule_strong=False`（默认/外部 MCP 保守水位）时给 `weak (0.68)`，防单条消息误翻转。
    2. 无 `before` 值域闭环的状态更新或同日冲突：
       - 赋予 `confidence <= conf_gate`，写库时经 `normalize_edge_strength()` 降标 `pending`。
    3. `resolve` / `evolve` 均标为 `weak`，仅作 1-hop 线索，不触发非预期多跳扩散。
    """
    if not existing_events:
        return EventEvolutionAssessment(
            relation=IncrementalRelation.NEW,
            note="无存量候选，按新事件入库",
        )

    # 1) 精确 ID 重复或同时间桶语义幂等去重
    inc_sig = _core_event_signature(incoming_event)
    inc_blob = _core_search_blob(incoming_event)
    has_inc_reason = bool(incoming_event.reason and incoming_event.reason.strip())

    for ex in existing_events:
        if ex.id == incoming_event.id:
            can_enrich = has_inc_reason and not (ex.reason and ex.reason.strip())
            enrich_id = ex.id if can_enrich else None
            return EventEvolutionAssessment(
                relation=IncrementalRelation.DUPLICATE,
                matched_event_id=ex.id,
                enrich_reason_for=enrich_id,
                note=f"事件 ID 幂等命中存量节点 {ex.id}",
            )

    best_dup: tuple[float, Event] | None = None
    for ex in existing_events:
        if not _same_temporal_bucket_for_dedup(ex, incoming_event):
            continue
        same_topic, _ = _events_same_topic(ex, incoming_event)
        if not same_topic:
            continue
        if not _same_value_or_empty(ex.after, incoming_event.after):
            continue
        if (
            _is_meaningful_value(ex.before)
            and _is_meaningful_value(incoming_event.before)
            and not _same_value_or_empty(ex.before, incoming_event.before)
        ):
            continue

        ex_sig = _core_event_signature(ex)
        sim = (
            1.0
            if (ex_sig and ex_sig == inc_sig)
            else _bigram_dice(_core_search_blob(ex), inc_blob)
        )

        if sim >= 0.85 and (best_dup is None or sim > best_dup[0]):
            best_dup = (sim, ex)

    if best_dup is not None:
        sim, ex = best_dup
        enrich_id = ex.id if (has_inc_reason and not (ex.reason and ex.reason.strip())) else None
        note = f"语义幂等去重命中 {ex.id}（sim={sim:.2f}）"
        if enrich_id:
            note += "，并无损补全缺失的 reason 字段"
        return EventEvolutionAssessment(
            relation=IncrementalRelation.DUPLICATE,
            matched_event_id=ex.id,
            enrich_reason_for=enrich_id,
            note=note,
        )

    # 2) 问题解决检测（RESOLVE）：无显式值域闭环时，故障修复优先归类为 RESOLVE 而非冲突覆盖
    if _has_resolve_semantics(incoming_event) and not _is_meaningful_value(incoming_event.before):
        issue_candidates = [
            ex
            for ex in existing_events
            if ex.id != incoming_event.id
            and is_valid_time_order(ex.ts, incoming_event.ts)
            and _events_same_topic(ex, incoming_event)[0]
            and _has_issue_semantics(ex)
        ]
        if issue_candidates:
            issue_candidates.sort(key=_ts_sort_key, reverse=True)
            issue_ev = issue_candidates[0]
            edge = CausalEdge(
                id=make_deterministic_edge_id(issue_ev.id, incoming_event.id, EdgeType.RESOLVE),
                from_event=issue_ev.id,
                to_event=incoming_event.id,
                type=EdgeType.RESOLVE,
                strength=EdgeStrength.WEAK,
                rationale=(
                    incoming_event.reason.strip()
                    if (incoming_event.reason and incoming_event.reason.strip())
                    else f"针对存量问题事件 {issue_ev.id} 的修复/解决动作"
                ),
                confidence=0.72,
                source_hash=incoming_event.source_hash,
                evidence="rule_inferred:issue_resolve",
            )
            return EventEvolutionAssessment(
                relation=IncrementalRelation.RESOLVE,
                matched_event_id=issue_ev.id,
                inferred_edges=[edge],
                note=f"识别为对问题事件 {issue_ev.id} 的解决动作，挂载 weak resolve 边",
            )

    # 3) 状态覆盖与冲突检测（SUPERSEDE）
    # 按候选质量筛选时间非逆序的覆盖源，优先选值域闭环且日期最新的最直接前驱
    supersede_candidates: list[tuple[int, int, tuple[int, str, str], Event, bool, bool]] = []
    for ex in existing_events:
        if ex.id == incoming_event.id:
            continue
        if not is_valid_time_order(ex.ts, incoming_event.ts):
            continue
        value_closed = _is_value_chain_override(ex, incoming_event, has_link_between=False)
        same_topic, strict_slot = _events_same_topic(ex, incoming_event)
        if value_closed:
            supersede_candidates.append(
                (2, 1 if strict_slot else 0, _ts_sort_key(ex), ex, True, strict_slot)
            )
            continue
        if not same_topic:
            continue
        if not _event_state_differs(ex, incoming_event):
            continue
        if not (
            _is_meaningful_value(incoming_event.after)
            or _has_revision_semantics(incoming_event)
            or _has_terminal_semantics(incoming_event)
        ):
            continue
        if (
            _has_revision_semantics(incoming_event)
            or _has_terminal_semantics(incoming_event)
            or strict_slot
        ):
            supersede_candidates.append(
                (1, 1 if strict_slot else 0, _ts_sort_key(ex), ex, False, strict_slot)
            )

    if supersede_candidates:
        supersede_candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        _, _, _, prev_ev, value_closed, _ = supersede_candidates[0]
        inc_conf = parse_confidence(incoming_event.confidence)
        effective_inc_conf = inc_conf if inc_conf is not None else 0.85

        t_prev = (prev_ev.ts or "unknown").strip()[:10]
        t_inc = (incoming_event.ts or "unknown").strip()[:10]
        same_day_diff_source = bool(
            t_prev != "unknown"
            and t_inc != "unknown"
            and t_prev == t_inc
            and (
                not prev_ev.source_hash
                or not incoming_event.source_hash
                or prev_ev.source_hash != incoming_event.source_hash
            )
        )

        if value_closed and effective_inc_conf >= 0.70:
            if allow_rule_strong:
                strength = EdgeStrength.STRONG
                edge_conf = 0.82
                severity: str = "warning"
                ev_tag = "rule_inferred:value_chain_supersede"
                msg = (
                    f"检测到值域闭环状态覆盖：{prev_ev.id}({prev_ev.after or prev_ev.object}) "
                    f"→ {incoming_event.id}({incoming_event.after or incoming_event.object})，"
                    "已挂载强覆盖边"
                )
            else:
                strength = EdgeStrength.WEAK
                edge_conf = 0.68
                severity = "warning"
                ev_tag = "rule_inferred:value_chain_supersede_conservative"
                msg = (
                    f"检测到值域闭环状态覆盖：{prev_ev.id}({prev_ev.after or prev_ev.object}) "
                    f"→ {incoming_event.id}({incoming_event.after or incoming_event.object})；"
                    "保守模式下已挂载 weak 线索边待核验"
                )
        else:
            # 无 before 值域闭环或低置信：赋予 <= conf_gate 置信度，经存储层闸门强制降标 pending
            strength = EdgeStrength.WEAK
            edge_conf = round(min(conf_gate, 0.55 if same_day_diff_source else 0.58), 2)
            severity = "conflict"
            ev_tag = (
                "rule_inferred:same_day_conflict_unclosed"
                if same_day_diff_source
                else "rule_inferred:temporal_supersede_unclosed"
            )
            old_v = prev_ev.after or prev_ev.object
            new_v = incoming_event.after or incoming_event.object
            msg = (
                f"检测到无 before 值域闭环的状态冲突：{prev_ev.id}({old_v}) "
                f"与 {incoming_event.id}({new_v}) 状态不一致，"
                "已挂载低置信待审边（经闸门降标 pending）"
            )

        rationale = (
            incoming_event.reason.strip()
            if (incoming_event.reason and incoming_event.reason.strip())
            else (
                f"增量记忆状态更新：由 {prev_ev.after or prev_ev.object or prev_ev.id} "
                f"变更为 {incoming_event.after or incoming_event.object or incoming_event.id}"
            )
        )
        edge = CausalEdge(
            id=make_deterministic_edge_id(prev_ev.id, incoming_event.id, EdgeType.SUPERSEDE),
            from_event=prev_ev.id,
            to_event=incoming_event.id,
            type=EdgeType.SUPERSEDE,
            strength=strength,
            rationale=rationale,
            confidence=edge_conf,
            source_hash=incoming_event.source_hash,
            evidence=ev_tag,
        )
        alert = ConflictAlert(
            existing_event_id=prev_ev.id,
            incoming_event_id=incoming_event.id,
            relation=IncrementalRelation.SUPERSEDE,
            severity=severity,  # type: ignore[arg-type]
            message=msg,
            existing_value=prev_ev.after or prev_ev.object,
            incoming_value=incoming_event.after or incoming_event.object,
        )
        return EventEvolutionAssessment(
            relation=IncrementalRelation.SUPERSEDE,
            matched_event_id=prev_ev.id,
            inferred_edges=[edge],
            conflicts=[alert],
            note=msg,
        )

    # 4) 同主题连续演进（EVOLVE）
    topic_peers = [
        ex
        for ex in existing_events
        if ex.id != incoming_event.id
        and is_valid_time_order(ex.ts, incoming_event.ts)
        and _events_same_topic(ex, incoming_event)[0]
    ]
    if topic_peers:
        topic_peers.sort(key=_ts_sort_key, reverse=True)
        prev_ev = topic_peers[0]
        edge = CausalEdge(
            id=make_deterministic_edge_id(prev_ev.id, incoming_event.id, EdgeType.EVOLVE),
            from_event=prev_ev.id,
            to_event=incoming_event.id,
            type=EdgeType.EVOLVE,
            strength=EdgeStrength.WEAK,
            rationale=(
                incoming_event.reason.strip()
                if (incoming_event.reason and incoming_event.reason.strip())
                else f"同主题 {incoming_event.subject or prev_ev.subject or ''} 的后续增量演进"
            ),
            confidence=0.66,
            source_hash=incoming_event.source_hash,
            evidence="rule_inferred:topic_evolve",
        )
        return EventEvolutionAssessment(
            relation=IncrementalRelation.EVOLVE,
            matched_event_id=prev_ev.id,
            inferred_edges=[edge],
            note=f"挂载同主题后续演进边 {prev_ev.id} → {incoming_event.id}",
        )

    return EventEvolutionAssessment(
        relation=IncrementalRelation.NEW,
        note="无同主题存量匹配，按新事件入库",
    )
